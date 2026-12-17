from typing import Annotated, Any

import pytest
from django.utils.functional import Promise
from django.utils.translation import gettext_lazy
from pydantic import (
    AfterValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_serializer,
    model_serializer,
)
from pydantic_core import PydanticCustomError

from hattori import JSONL, Created, HattoriAPI, Router, Schema
from hattori.errors import ConfigError, HttpError
from hattori.renderers import BaseRenderer, JSONRenderer
from hattori.testing import TestClient

RESPONSE_SHAPES = ["instance", "dict", "list", "optional"]


def _respond(model: type[Schema], values: dict[str, Any], shape: str) -> Any:
    """What an endpoint sends for ``values`` returned as ``shape`` of ``model``."""
    annotation, value = {
        "instance": (model, model(**values)),
        "dict": (model, values),
        "list": (list[model], [model(**values)]),
        "optional": (model | None, model(**values)),
    }[shape]
    api = HattoriAPI()

    @api.get("/payload")
    def payload(request) -> annotation:
        return value

    response = TestClient(api).get("/payload")
    assert response.status_code == 200
    body = response.json()
    return body[0] if shape == "list" else body


@pytest.mark.parametrize("shape", RESPONSE_SHAPES)
def test_model_serializer_shapes_every_response(shape):
    class Payload(Schema):
        public: str
        secret: str

        @model_serializer(mode="wrap")
        def redact(self, handler, info):
            assert info.context["request"].path == "/payload"
            data = handler(self)
            del data["secret"]
            return data

    values = {"public": "hello", "secret": "hidden"}
    assert _respond(Payload, values, shape) == {"public": "hello"}


@pytest.mark.parametrize("shape", ["bare", "list", "optional", "nested"])
def test_model_dump_override_on_a_response_schema_is_rejected(shape):
    # A response is dumped by the declared type's pydantic serializer, which
    # never calls model_dump, so an override could only be silently ignored.
    class Payload(Schema):
        public: str

        def model_dump(self, **kwargs):
            return super().model_dump(**kwargs)

    class Envelope(Schema):
        payload: Payload

    annotation = {
        "bare": Payload,
        "list": list[Payload],
        "optional": Payload | None,
        "nested": Envelope,
    }[shape]
    api = HattoriAPI()

    with pytest.raises(ConfigError, match="Payload, which overrides model_dump"):

        @api.get("/payload")
        def payload(request) -> annotation:
            return None


def test_model_dump_override_on_a_request_schema_is_allowed():
    class Payload(Schema):
        public: str

        def model_dump(self, **kwargs):
            return super().model_dump(**kwargs)

    api = HattoriAPI()

    @api.post("/payload")
    def payload(request, data: Payload) -> dict:
        return {"public": data.public}

    response = TestClient(api).post("/payload", json={"public": "hello"})
    assert response.status_code == 200
    assert response.json() == {"public": "hello"}


@pytest.mark.parametrize("as_model", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("legacy_pydantic", [False, True])
def test_lazy_translations_in_json_responses(
    as_model, stream, legacy_pydantic, monkeypatch
):
    if legacy_pydantic:
        monkeypatch.setattr(
            "hattori.operation.pydantic_version", [2, 10], raising=False
        )

    class Payload(Schema):
        message: Any

    payload = {"message": [gettext_lazy("Hello")]}
    value = Payload(**payload) if as_model else payload
    annotation = Payload if as_model else dict
    api = HattoriAPI()

    if stream:

        @api.get("/lazy")
        def lazy(request) -> JSONL[annotation]:
            yield value

    else:

        @api.get("/lazy")
        def lazy(request) -> annotation:
            return value

    response = TestClient(api).get("/lazy")
    assert response.status_code == 200
    assert response.content == b'{"message":["Hello"]}' + (b"\n" if stream else b"")
    assert isinstance(payload["message"][0], Promise)


def test_request_is_passed_in_context_when_supported():
    class SchemaWithCustomSerializer(Schema):
        test1: str
        test2: str

        @model_serializer(mode="wrap")
        def ser_model(self, handler, info):
            assert "request" in info.context
            assert info.context["request"].path == "/test"  # check it is HttRequest
            assert "response_status" in info.context

            return handler(self)

    def api_endpoint_test(
        request,
    ) -> SchemaWithCustomSerializer:
        return {
            "test1": "foo",
            "test2": "bar",
        }

    router = Router()
    router.add_api_operation("/test", ["GET"], api_endpoint_test)

    TestClient(router).get("/test")


def test_custom_renderers_keep_python_values():
    class Payload(Schema):
        value: int
        values: set[int]
        message: Any

        @field_serializer("value", when_used="json")
        def as_text(self, value) -> str:
            return str(value)

    class PythonRenderer(BaseRenderer):
        media_type = "text/plain"

        def render(self, request, data, *, response_status):
            assert data["value"] == 0
            assert data["values"] == {0}
            assert isinstance(data["message"], Promise)
            return "ok"

    api = HattoriAPI(renderer=PythonRenderer())

    @api.get("/payload")
    def payload(request) -> Payload:
        return Payload(value=0, values={0}, message=gettext_lazy("Hello"))

    assert TestClient(api).get("/payload").content == b"ok"


def test_streamed_items_use_json_serialization():
    class Payload(Schema):
        value: int
        values: set[int]

        @field_serializer("value", when_used="json")
        def as_text(self, value) -> str:
            return str(value)

    api = HattoriAPI()

    @api.get("/payload")
    def payload(request) -> JSONL[Payload]:
        yield Payload(value=0, values={0})

    assert TestClient(api).get("/payload").content == b'{"value":"0","values":[0]}\n'


@pytest.mark.parametrize("annotation", [float, list[float], dict[str, float]])
def test_default_json_uses_null_for_nonfinite_floats(annotation):
    api = HattoriAPI()
    value = float("inf")

    @api.get("/payload")
    def payload(request) -> annotation:
        if annotation is float:
            return value
        if annotation == list[float]:
            return [value]
        return {"value": value}

    expected = {
        float: b"null",
        list[float]: b"[null]",
        dict[str, float]: b'{"value":null}',
    }
    assert TestClient(api).get("/payload").content == expected[annotation]


@pytest.mark.parametrize("dynamic", [False, True])
def test_model_nan_setting_still_produces_json_null(dynamic):
    class CustomFloat(Schema):
        model_config = ConfigDict(ser_json_inf_nan="strings")
        number: float

    annotation = list[Any] if dynamic else list[CustomFloat]
    api = HattoriAPI()

    @api.get("/payload")
    def payload(request) -> annotation:
        return [CustomFloat(number=float("nan"))]

    assert TestClient(api).get("/payload").content == b'[{"number":null}]'


def test_duplicate_aliases_only_emit_the_final_value():
    class Aliased(Schema):
        first: str = Field(serialization_alias="value")
        last: str = Field(serialization_alias="value")

    api = HattoriAPI()

    @api.get("/payload", by_alias=True)
    def payload(request) -> Aliased:
        return Aliased(first="private", last="public")

    assert TestClient(api).get("/payload").content == b'{"value":"public"}'


def test_response_validation_keeps_field_location_and_custom_error():
    def reject(value):
        raise PydanticCustomError("invalid_item", "Invalid item")

    api = HattoriAPI()

    @api.get("/payload")
    def payload(request) -> list[Annotated[int, AfterValidator(reject)]]:
        return [1]

    with pytest.raises(ValidationError) as exc:
        TestClient(api).get("/payload")
    assert exc.value.title == "HattoriResponseSchema"
    assert exc.value.errors()[0]["loc"] == ("response", 0)
    assert exc.value.errors()[0]["type"] == "invalid_item"


@pytest.mark.parametrize("hook", ["renderer", "api"])
def test_json_response_hooks_receive_dumped_data(hook):
    class CustomRenderer(JSONRenderer):
        def render(self, request, data, *, response_status):
            return super().render(
                request, [response_status, data], response_status=response_status
            )

    class CustomAPI(HattoriAPI):
        def create_response(self, request, data, **kwargs):
            status = (
                kwargs["temporal_response"].status_code
                if "temporal_response" in kwargs
                else kwargs["status"]
            )
            return super().create_response(request, [status, data], **kwargs)

    api = CustomAPI() if hook == "api" else HattoriAPI(renderer=CustomRenderer())

    @api.get("/payload")
    def payload(request, value: int) -> Created[int]:
        return Created(value)

    client = TestClient(api)
    assert client.get("/payload?value=10").json() == [201, 10]
    status, body = client.get("/payload").json()
    assert status == 422
    assert body["detail"][0]["loc"] == ["query", "value"]


@pytest.fixture
def typed_json_client():
    api = HattoriAPI()

    @api.get("/payload")
    def payload(request, value: int) -> int:
        if value < 0:
            raise HttpError(400, "negative")
        return value

    return TestClient(api)


@pytest.mark.parametrize(
    "owner, method", [(HattoriAPI, "create_response"), (JSONRenderer, "render")]
)
@pytest.mark.parametrize(
    "path, status",
    [("/payload?value=1", 200), ("/payload?value=-1", 400), ("/payload", 422)],
)
def test_class_response_hooks_can_redact_json(
    typed_json_client, monkeypatch, owner, method, path, status
):
    original = getattr(owner, method)

    def redact(self, request, data, **kwargs):
        return original(self, request, {"redacted": True}, **kwargs)

    monkeypatch.setattr(owner, method, redact)
    response = typed_json_client.get(path)
    assert response.status_code == status
    assert response.json() == {"redacted": True}


def test_default_json_skips_renderer_for_typed_success_and_framework_errors(
    typed_json_client, monkeypatch
):
    def unexpected_second_pass(data):
        pytest.fail("typed JSON body passed through json_dumps")

    monkeypatch.setattr("hattori.renderers.json_dumps", unexpected_second_pass)
    client = typed_json_client
    assert client.get("/payload?value=1").content == b"1"
    assert client.get("/payload?value=-1").json() == {"detail": "negative"}
    assert client.get("/payload").status_code == 422


def test_response_field_rules_survive_direct_validation():
    def read_field(value, info):
        assert info.field_name == "response"
        assert info.data == {}
        assert info.context["response_status"] == 200
        return value + 1

    api = HattoriAPI()

    @api.get("/validated")
    def validated(request) -> Annotated[int, AfterValidator(read_field)]:
        return 41

    @api.get("/excluded")
    def excluded(request) -> Annotated[str, Field(exclude=True)]:
        return "private"

    client = TestClient(api)
    assert client.get("/validated").json() == 42
    assert client.get("/excluded").content == b"null"
