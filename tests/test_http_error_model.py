"""The HttpError body is declared once and drives both the response and the spec.

An operation with a request body documents a 400, because a body that cannot be
parsed raises ``HttpError(400)``. Before ``set_http_error_model`` that schema
was fixed at ``{"detail": str}``, so a project that replaced the ``HttpError``
handler published a 400 body it never sent.
"""

from dataclasses import dataclass
from enum import StrEnum
from http import HTTPStatus
from typing import Annotated, Literal, Self

import pytest
from django.core.exceptions import BadRequest, PermissionDenied, SuspiciousOperation
from django.http import Http404
from openapi_contract import export_contract, validate_response
from pydantic import MISSING, ConfigDict, Field

from hattori import ApiError, APIReturn, HattoriAPI, HttpErrorBody, Schema
from hattori.errors import (
    ConfigError,
    HttpError,
    HttpErrorResponse,
    get_http_error_model,
    set_http_error_model,
)
from hattori.testing import TestClient


class Item(Schema):
    name: str


class Problem(HttpErrorBody):
    """Nothing like the shipped ``{detail: str}``."""

    code: str
    message: str

    @classmethod
    def from_error(cls, error: HttpError) -> Self:
        status = HTTPStatus(error.status_code)
        return cls(code=status.name.lower(), message=str(error))


class MalformedBody(HttpErrorBody):
    code: Literal["malformed_body"] = "malformed_body"
    message: str

    @classmethod
    def from_error(cls, error: HttpError) -> Self:
        return cls(message=str(error))


class NameTaken(ApiError):
    code = 400
    error_code = "name_taken"
    message = "That name is taken"


def _api() -> HattoriAPI:
    api = HattoriAPI()

    @api.post("/items")
    def create_item(request, item: Item) -> Item:
        return item

    @api.post("/unique-items")
    def create_unique_item(request, item: Item) -> Item | NameTaken:
        return item

    @api.get("/teapot")
    def teapot(request) -> Item:
        raise HttpError(418, "Short and stout")

    @api.get("/items")
    def list_items(request) -> list[Item]:
        return []

    @api.get("/missing")
    def missing(request) -> Item:
        raise Http404("No such item")

    @api.get("/private")
    def private(request) -> Item:
        raise PermissionDenied("Staff only")

    @api.get("/malformed")
    def malformed(request) -> Item:
        raise BadRequest("Unreadable")

    @api.get("/suspicious")
    def suspicious(request) -> Item:
        raise SuspiciousOperation("Tampered")

    return api


@pytest.fixture
def problem_model():
    original = get_http_error_model()
    set_http_error_model(Problem)
    yield
    set_http_error_model(original)


def test_default_body_is_detail():
    assert get_http_error_model() is HttpErrorResponse
    api = _api()
    document = export_contract(api)

    response = TestClient(api).post(
        "/items", body=b"{", content_type="application/json"
    )

    assert response.status_code == 400
    assert response.json() == {"detail": "Cannot parse request body"}
    validate_response(document, "/api/items", response, method="post")
    assert document["paths"]["/api/items"]["post"]["responses"]["400"]["content"][
        "application/json"
    ]["schema"] == {"$ref": "#/components/schemas/HttpErrorResponse"}


def test_custom_model_shapes_the_response_and_the_spec(problem_model):
    api = _api()
    document = export_contract(api)

    response = TestClient(api).post(
        "/items", body=b"{", content_type="application/json"
    )

    assert response.status_code == 400
    assert response.json() == {
        "code": "bad_request",
        "message": "Cannot parse request body",
    }
    validate_response(document, "/api/items", response, method="post")
    schemas = document["components"]["schemas"]
    assert set(schemas["Problem"]["properties"]) == {"code", "message"}
    assert "HttpErrorResponse" not in schemas


def test_custom_model_is_documented_beside_a_declared_400(problem_model):
    api = _api()
    document = export_contract(api)

    schema = document["paths"]["/api/unique-items"]["post"]["responses"]["400"][
        "content"
    ]["application/json"]["schema"]

    assert schema == {
        "anyOf": [
            {"$ref": "#/components/schemas/NameTaken"},
            {"$ref": "#/components/schemas/Problem"},
        ]
    }
    malformed = TestClient(api).post(
        "/unique-items", body=b"{", content_type="application/json"
    )
    validate_response(document, "/api/unique-items", malformed, method="post")


def test_every_http_error_uses_the_model(problem_model):
    response = TestClient(_api()).get("/teapot")

    assert response.status_code == 418
    assert response.json() == {"code": "im_a_teapot", "message": "Short and stout"}


@pytest.mark.parametrize(
    "method,path,status,body",
    [
        ("GET", "/missing", 404, {"code": "not_found", "message": "Not Found"}),
        ("GET", "/private", 403, {"code": "forbidden", "message": "Forbidden"}),
        ("GET", "/malformed", 400, {"code": "bad_request", "message": "Bad Request"}),
        ("GET", "/suspicious", 400, {"code": "bad_request", "message": "Bad Request"}),
        ("GET", "/", 404, {"code": "not_found", "message": "Not Found"}),
        (
            "PUT",
            "/teapot",
            405,
            {"code": "method_not_allowed", "message": "Method Not Allowed"},
        ),
    ],
)
def test_errors_the_framework_answers_use_the_model(
    problem_model, settings, method, path, status, body
):
    settings.DEBUG = False

    response = TestClient(_api()).request(method, path)

    assert response.status_code == status
    assert response.json() == body


def test_errors_the_framework_answers_reach_an_http_error_handler():
    api = _api()

    @api.exception_handler(HttpError)
    def envelope(request, exc):
        return api.create_response(
            request, {"error": exc.status_code}, status=exc.status_code
        )

    client = TestClient(api)

    assert client.get("/missing").json() == {"error": 404}
    assert client.get("/private").json() == {"error": 403}
    assert client.get("/malformed").json() == {"error": 400}
    assert client.get("/").json() == {"error": 404}
    assert client.put("/teapot").json() == {"error": 405}
    assert client.put("/teapot")["Allow"] == "GET, HEAD, OPTIONS"


def test_operations_without_a_body_document_no_400(problem_model):
    document = export_contract(_api())

    assert "400" not in document["paths"]["/api/items"]["get"]["responses"]


def test_a_user_model_of_the_same_name_is_not_clobbered(problem_model):
    api = HattoriAPI()

    class Problem(Schema):  # the user's own, unrelated model
        severity: int

    @api.post("/problems")
    def report(request, problem: Problem) -> Problem:
        return problem

    schemas = export_contract(api)["components"]["schemas"]

    assert set(schemas["Problem"]["properties"]) == {"severity"}
    assert set(schemas["Problem_2"]["properties"]) == {"code", "message"}


def test_model_must_subclass_http_error_body():
    class NotABody(Schema):
        detail: str

    with pytest.raises(ConfigError, match="must subclass hattori.HttpErrorBody"):
        set_http_error_model(NotABody)  # type: ignore[arg-type]
    with pytest.raises(ConfigError):
        set_http_error_model("Problem")  # type: ignore[arg-type]
    assert get_http_error_model() is HttpErrorResponse


def test_base_model_requires_from_error():
    with pytest.raises(NotImplementedError):
        HttpErrorBody.from_error(HttpError(400, "x"))


def test_status_override_and_fallback_follow_changes_to_cached_schema(problem_model):
    api = _api()
    client = TestClient(api)
    original = api.get_openapi_schema()
    set_http_error_model(MalformedBody, status=400)
    try:
        assert get_http_error_model(400) is MalformedBody
        assert get_http_error_model(415) is get_http_error_model() is Problem
        document = export_contract(api)
        assert api.get_openapi_schema() is not original
        malformed = client.post("/items", body=b"{", content_type="application/json")
        unsupported = client.post("/items", body=b"{", content_type="text/plain")
        assert malformed.json() == {
            "code": "malformed_body",
            "message": "Cannot parse request body",
        }
        assert unsupported.json()["code"] == "unsupported_media_type"
        for response in (malformed, unsupported):
            validate_response(document, "/api/items", response, method="post")

        set_http_error_model(HttpErrorResponse)
        assert get_http_error_model(400) is MalformedBody
        assert get_http_error_model(415) is HttpErrorResponse
        assert "Problem" not in export_contract(api)["components"]["schemas"]
    finally:
        set_http_error_model(None, status=400)

    assert get_http_error_model(400) is HttpErrorResponse
    assert "MalformedBody" not in export_contract(api)["components"]["schemas"]


def test_framework_error_joins_multiple_declared_errors():
    class NameReserved(ApiError):
        code = 400
        error_code = "name_reserved"

    api = HattoriAPI()

    @api.post("/items")
    def create(request, item: Item) -> NameTaken | NameReserved:
        return NameTaken() if item.name == "taken" else NameReserved()

    client = TestClient(api)
    set_http_error_model(MalformedBody, status=400)
    try:
        document = export_contract(api)
        responses = document["paths"]["/api/items"]["post"]["responses"]
        schema = responses["400"]["content"]["application/json"]["schema"]
        mapping = {
            "name_taken": "#/components/schemas/NameTaken",
            "name_reserved": "#/components/schemas/NameReserved",
            "malformed_body": "#/components/schemas/MalformedBody",
        }
        assert schema == {
            "oneOf": [{"$ref": ref} for ref in mapping.values()],
            "discriminator": {"propertyName": "code", "mapping": mapping},
        }
        assert "code" in document["components"]["schemas"]["MalformedBody"]["required"]
        for response in (
            client.post("/items", json={"name": "taken"}),
            client.post("/items", json={"name": "reserved"}),
            client.post("/items", body=b"{", content_type="application/json"),
        ):
            validate_response(document, "/api/items", response, method="post")
    finally:
        set_http_error_model(None, status=400)


def test_duplicate_code_keeps_framework_error_separate():
    class DuplicateCode(HttpErrorResponse):
        code: Literal["name_taken"] = "name_taken"

    set_http_error_model(DuplicateCode, status=400)
    try:
        document = export_contract(_api())
    finally:
        set_http_error_model(None, status=400)

    responses = document["paths"]["/api/unique-items"]["post"]["responses"]
    assert responses["400"]["content"]["application/json"]["schema"] == {
        "anyOf": [
            {"$ref": "#/components/schemas/NameTaken"},
            {"$ref": "#/components/schemas/DuplicateCode"},
        ]
    }


@pytest.mark.parametrize("status", [99, 600, "400"])
def test_invalid_http_status_is_refused(status):
    with pytest.raises(ConfigError, match="HTTP status"):
        set_http_error_model(MalformedBody, status=status)


@pytest.mark.parametrize("omit_app_code", [False, True])
@pytest.mark.parametrize("omit_framework_code", [False, True])
def test_code_discriminator_requires_both_codes_on_the_wire(
    omit_app_code, omit_framework_code
):
    class DomainBody(Schema):
        code: Literal["name_taken"] = "name_taken"
        message: str

    class Taken(APIReturn[DomainBody]):
        code = 400

    class ConditionalBody(MalformedBody):
        code: Literal["malformed_body"] = Field(
            default="malformed_body", exclude_if=lambda value: value == "malformed_body"
        )

    api = HattoriAPI()

    @api.post("/items", exclude_defaults=omit_app_code)
    def create(request, item: Item) -> Item | Taken:
        return Taken(DomainBody(message="Name taken"))

    set_http_error_model(
        ConditionalBody if omit_framework_code else MalformedBody, status=400
    )
    try:
        document = export_contract(api)
        client = TestClient(api)
        taken = client.post("/items", json={"name": "taken"})
        malformed = client.post("/items", body=b"{", content_type="application/json")
    finally:
        set_http_error_model(None, status=400)

    for response, omitted in ((taken, omit_app_code), (malformed, omit_framework_code)):
        assert ("code" not in response.json()) == omitted
        validate_response(document, "/api/items", response, method="post")
    responses = document["paths"]["/api/items"]["post"]["responses"]
    schema = responses["400"]["content"]["application/json"]["schema"]
    if omit_app_code or omit_framework_code:
        assert "anyOf" in schema
        assert "discriminator" not in schema
    else:
        assert schema["discriminator"]["propertyName"] == "code"
        assert "code" in document["components"]["schemas"]["DomainBody"]["required"]


@pytest.mark.parametrize("named", [False, True])
def test_code_union_keeps_annotations_when_framework_error_joins(named):
    class Taken(Schema):
        code: Literal["taken"]

    class Reserved(Schema):
        code: Literal["reserved"]

    problems = Annotated[
        Taken | Reserved,
        Field(
            discriminator="code",
            title="Name errors",
            description="Name error",
            examples=[{"code": "reserved"}],
        ),
    ]
    type Problems = problems

    class NameErrorResponse(APIReturn[Problems if named else problems]):
        code = 400

    api = HattoriAPI()

    @api.post("/items")
    def create(request, item: Item) -> Item | NameErrorResponse:
        return NameErrorResponse(Taken(code="taken"))

    set_http_error_model(MalformedBody, status=400)
    try:
        document = export_contract(api)
    finally:
        set_http_error_model(None, status=400)

    responses = document["paths"]["/api/items"]["post"]["responses"]
    schema = responses["400"]["content"]["application/json"]["schema"]
    if named:
        assert len(document["components"]["schemas"]["Problems"]["oneOf"]) == 2
    assert schema["title"] == "Name errors"
    assert schema["description"] == "Name error"
    assert schema["examples"] == [{"code": "reserved"}]
    assert len(schema["oneOf"]) == 3
    assert set(schema["discriminator"]["mapping"]) == {
        "taken",
        "reserved",
        "malformed_body",
    }


@pytest.mark.parametrize("default", ["malformed", MISSING])
def test_missing_sentinel_can_omit_a_defaulted_code(default):
    class MaybeMissing(HttpErrorBody):
        code: Literal["malformed"] | MISSING = default
        message: str

        @classmethod
        def from_error(cls, error):
            return cls(message=str(error), code=MISSING)

    api = _api()
    set_http_error_model(MaybeMissing, status=400)
    try:
        document = export_contract(api)
        response = TestClient(api).post(
            "/unique-items", body=b"{", content_type="application/json"
        )
    finally:
        set_http_error_model(None, status=400)

    assert "code" not in response.json()
    validate_response(document, "/api/unique-items", response, method="post")
    responses = document["paths"]["/api/unique-items"]["post"]["responses"]
    assert "anyOf" in responses["400"]["content"]["application/json"]["schema"]


def test_referenced_constant_codes_join_the_discriminator():
    type MalformedCode = Literal["malformed"]

    class Malformed(HttpErrorBody):
        code: MalformedCode

        @classmethod
        def from_error(cls, error):
            return cls(code="malformed")

    class Reason(StrEnum):
        TAKEN = "taken"

    class TakenBody(Schema):
        code: Reason = Reason.TAKEN

    class Taken(APIReturn[TakenBody]):
        code = 400

    api = HattoriAPI()

    @api.post("/items")
    def create(request, item: Item) -> Item | Taken:
        return Taken(TakenBody())

    set_http_error_model(Malformed, status=400)
    try:
        document = export_contract(api)
        client = TestClient(api)
        for response in (
            client.post("/items", json={"name": "taken"}),
            client.post("/items", body=b"{", content_type="application/json"),
        ):
            validate_response(document, "/api/items", response, method="post")
    finally:
        set_http_error_model(None, status=400)

    responses = document["paths"]["/api/items"]["post"]["responses"]
    schema = responses["400"]["content"]["application/json"]["schema"]
    assert schema["discriminator"]["mapping"] == {
        "taken": "#/components/schemas/TakenBody",
        "malformed": "#/components/schemas/Malformed",
    }


@pytest.mark.parametrize(
    "options", [{}, {"exclude_unset": True}, {"exclude_defaults": True}]
)
def test_defaulted_dataclass_code_follows_serialization(options):
    @dataclass
    class TakenBody:
        code: Literal["taken"] = "taken"

    class Taken(APIReturn[TakenBody]):
        code = 400

    api = HattoriAPI()

    @api.post("/items", **options)
    def create(request, item: Item) -> Item | Taken:
        return Taken(TakenBody())

    set_http_error_model(MalformedBody, status=400)
    try:
        document = export_contract(api)
        response = TestClient(api).post("/items", json={"name": "taken"})
    finally:
        set_http_error_model(None, status=400)

    validate_response(document, "/api/items", response, method="post")
    responses = document["paths"]["/api/items"]["post"]["responses"]
    schema = responses["400"]["content"]["application/json"]["schema"]
    if options.get("exclude_defaults"):
        assert response.json() == {}
        assert "anyOf" in schema
    else:
        assert response.json() == {"code": "taken"}
        assert set(schema["discriminator"]["mapping"]) == {"taken", "malformed_body"}


def test_nested_union_aliases_are_resolved_only_at_the_response_site():
    class Taken(Schema):
        code: Literal["taken"] = "taken"

    class Reserved(Schema):
        code: Literal["reserved"] = "reserved"

    class Blocked(Schema):
        code: Literal["blocked"] = "blocked"

    type Pair[T] = T | Reserved
    type Problems = Pair[Taken] | Blocked

    class Bad(APIReturn[Annotated[Problems, Field(description="Name errors")]]):
        code = 400

    class Conflict(APIReturn[Pair[Taken]]):
        code = 409

    api = HattoriAPI()

    @api.post("/items")
    def create(request, item: Item) -> Bad | Conflict:
        return Bad(Taken())

    set_http_error_model(MalformedBody, status=400)
    try:
        document = export_contract(api)
    finally:
        set_http_error_model(None, status=400)

    responses = document["paths"]["/api/items"]["post"]["responses"]
    bad = responses["400"]["content"]["application/json"]["schema"]
    conflict = responses["409"]["content"]["application/json"]["schema"]
    assert bad["description"] == "Name errors"
    assert set(bad["discriminator"]["mapping"]) == {
        "taken",
        "reserved",
        "blocked",
        "malformed_body",
    }
    assert set(conflict["discriminator"]["mapping"]) == {"taken", "reserved"}
    components = document["components"]["schemas"]
    pair = next(schema for key, schema in components.items() if key.startswith("Pair"))
    assert "anyOf" in pair


def test_explicit_required_codes_are_preserved_once():
    class Malformed(HttpErrorBody):
        model_config = ConfigDict(json_schema_extra={"required": ["code"]})
        code: Literal["malformed"] = "malformed"

        @classmethod
        def from_error(cls, error):
            return cls()

    class TakenBody(Schema):
        model_config = ConfigDict(json_schema_extra={"required": ["code"]})
        code: Literal["taken"] = "taken"

    class Taken(APIReturn[TakenBody]):
        code = 400

    api = HattoriAPI()

    @api.post("/items")
    def create(request, item: Item) -> Item | Taken:
        return Taken(TakenBody())

    set_http_error_model(Malformed, status=400)
    try:
        document = export_contract(api)
    finally:
        set_http_error_model(None, status=400)

    for name in ("Malformed", "TakenBody"):
        assert document["components"]["schemas"][name]["required"] == ["code"]


def test_constraints_beside_a_union_reference_stay_in_force():
    class Taken(Schema):
        code: Literal["taken"]
        value: int

    class Reserved(Schema):
        code: Literal["reserved"]
        value: int

    type Problems = Taken | Reserved
    constraints = [
        {"properties": {"value": {"minimum": 4}}},
        {"properties": {"value": {"maximum": 1}}},
    ]

    class Conflict(
        APIReturn[Annotated[Problems, Field(json_schema_extra={"anyOf": constraints})]]
    ):
        code = 409

    api = HattoriAPI()

    @api.get("/items")
    def items(request) -> Conflict:
        return Conflict(Taken(code="taken", value=4))

    document = export_contract(api)
    responses = document["paths"]["/api/items"]["get"]["responses"]
    schema = responses["409"]["content"]["application/json"]["schema"]
    assert schema["$ref"] == "#/components/schemas/Problems"
    assert schema["anyOf"] == constraints
    validate_response(document, "/api/items", TestClient(api).get("/items"))


def test_alias_of_one_branch_keeps_its_own_description():
    class Taken(Schema):
        code: Literal["taken"]

    class Reserved(Schema):
        code: Literal["reserved"]

    type Result = Taken

    class Conflict(
        APIReturn[Annotated[Result, Field(description="Name taken")] | Reserved]
    ):
        code = 409

    api = HattoriAPI()

    @api.get("/items")
    def read(request) -> Conflict:
        return Conflict(Taken(code="taken"))

    document = export_contract(api)
    responses = document["paths"]["/api/items"]["get"]["responses"]
    schema = responses["409"]["content"]["application/json"]["schema"]
    assert "description" not in schema
    assert schema["oneOf"][0]["description"] == "Name taken"


def test_explicit_discriminator_points_to_the_final_union_branches():
    class Taken(Schema):
        code: Literal["taken"] = "taken"

    class Reserved(Schema):
        code: Literal["reserved"] = "reserved"

    class Blocked(Schema):
        code: Literal["blocked"] = "blocked"

    type Pair = Taken | Reserved

    class Conflict(APIReturn[Annotated[Pair | Blocked, Field(discriminator="code")]]):
        code = 409

    api = HattoriAPI()

    @api.get("/items")
    def read(request) -> Conflict:
        return Conflict(Taken())

    document = export_contract(api)
    responses = document["paths"]["/api/items"]["get"]["responses"]
    schema = responses["409"]["content"]["application/json"]["schema"]
    assert schema["discriminator"]["mapping"] == {
        "taken": "#/components/schemas/Taken",
        "reserved": "#/components/schemas/Reserved",
        "blocked": "#/components/schemas/Blocked",
    }
    validate_response(document, "/api/items", TestClient(api).get("/items"))


@pytest.mark.parametrize("nested", [False, True])
def test_explicit_tag_can_be_omitted_by_the_response_serializer(nested):
    class Taken(Schema):
        code: Literal["taken"] = "taken"

    class Reserved(Schema):
        code: Literal["reserved"] = "reserved"

    class Invalid(Schema):
        code: Literal["invalid"] = "invalid"

    class Blocked(Schema):
        code: Literal["blocked"] = "blocked"

    type NameProblems = Taken | Reserved
    type OtherProblems = Invalid | Blocked
    problems = NameProblems | OtherProblems if nested else Taken | Reserved

    class Bad(APIReturn[Annotated[problems, Field(discriminator="code")]]):
        code = 400

    api = HattoriAPI()

    @api.post("/items", exclude_defaults=True)
    def create(request, item: Item) -> Bad:
        return Bad(Taken())

    document = export_contract(api)
    response = TestClient(api).post("/items", json={"name": "taken"})
    assert response.json() == {}
    validate_response(document, "/api/items", response, method="post")


@pytest.mark.parametrize("extend", [False, True])
def test_omitted_tag_preserves_union_and_sibling_constraints(extend):
    class Taken(Schema):
        code: Literal["taken"] = "taken"
        name: str

    class Reserved(Schema):
        code: Literal["reserved"] = "reserved"
        owner: str

    constraints = [{"properties": {"name": {"minLength": 1}}}]

    class Bad(
        APIReturn[
            Annotated[
                Taken | Reserved,
                Field(discriminator="code", json_schema_extra={"anyOf": constraints}),
            ]
        ]
    ):
        code = 400

    api = HattoriAPI()

    alternative = {"type": "string"}
    content = {"application/json": {"schema": {"anyOf": [alternative]}}}
    extra = {"responses": {400: {"content": content}}} if extend else {}

    @api.get("/items", exclude_defaults=True, openapi_extra=extra)
    def read(request) -> Bad:
        return Bad(Taken(name="item"))

    document = export_contract(api)
    response = document["paths"]["/api/items"]["get"]["responses"]["400"]
    schema = response["content"]["application/json"]["schema"]
    if extend:
        assert schema["anyOf"][1] == alternative
        schema = schema["anyOf"][0]
    assert schema["anyOf"] == constraints
    assert {arm["$ref"] for arm in schema["allOf"][0]["anyOf"]} == {
        "#/components/schemas/Taken",
        "#/components/schemas/Reserved",
    }
    validate_response(document, "/api/items", TestClient(api).get("/items"))
