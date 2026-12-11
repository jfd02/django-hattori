import pytest
from pydantic import model_validator

from hattori import APIReturn, Field, HattoriAPI, Schema
from hattori.testing import TestClient


class UserOut(Schema):
    id: int
    name: str

    @model_validator(mode="after")
    def validated(self):
        self.record_validation()
        return self

    def record_validation(self):
        pass


class UserOutSub(UserOut):
    extra: str = "default"


class ErrorOut(Schema):
    detail: str


class AliasOut(Schema):
    user_name: str = Field(serialization_alias="userName")


class BadRequest(APIReturn[ErrorOut]):
    code = 400


class Created(APIReturn[UserOut]):
    code = 201


class Redirect(APIReturn[ErrorOut]):
    code = 300


class ServerError(APIReturn[ErrorOut]):
    code = 500


class NoContent(APIReturn[None]):
    code = 204


api = HattoriAPI()


@api.get("/status_dict")
def status_dict(request) -> UserOut | BadRequest:
    return {"id": 1, "name": "John"}


@api.get("/status_error")
def status_error(request) -> UserOut | BadRequest:
    return BadRequest({"detail": "bad request"})


@api.get("/status_none")
def status_none(request) -> NoContent:
    return NoContent(None)


@api.get("/status_ellipsis")
def status_ellipsis(request, code: int) -> UserOut | ServerError:
    if code == 200:
        return {"id": 1, "name": "John"}
    return ServerError({"detail": "fallback"})


@api.get("/status_code_groups")
def status_code_groups(request, code: int) -> UserOut | Created | Redirect:
    if code == 200:
        return {"id": 1, "name": "John"}
    if code == 201:
        return Created({"id": 1, "name": "John"})
    return Redirect({"detail": "redirect"})


@api.get("/status_model_instance")
def status_model_instance(request) -> Created:
    return Created(UserOut.model_construct(id=1, name="John"))


@api.get("/model_instance")
def model_instance(request) -> UserOut:
    return UserOut.model_construct(id=1, name="John")


@api.get("/model_subclass")
def model_subclass(request) -> UserOut:
    return UserOutSub.model_construct(id=1, name="John", extra="bonus")


@api.get("/dict_result")
def dict_result(request) -> UserOut:
    return {"id": 1, "name": "John"}


@api.get("/union_response")
def union_response(request, q: int) -> int | UserOut | BadRequest:
    if q == 0:
        return 1
    return UserOut.model_construct(id=1, name="John")


@api.get("/list_response")
def list_response(request) -> list[UserOut]:
    return [{"id": 1, "name": "John"}]


@api.get("/by_alias_response", by_alias=True)
def by_alias_response(request) -> AliasOut:
    return AliasOut(user_name="Alice")


client = TestClient(api)


class TestStatusBasic:
    def test_status_with_dict(self):
        response = client.get("/status_dict")
        assert response.status_code == 200
        assert response.json() == {"id": 1, "name": "John"}

    def test_status_error_code(self):
        response = client.get("/status_error")
        assert response.status_code == 400
        assert response.json() == {"detail": "bad request"}

    def test_status_none_204(self):
        response = client.get("/status_none")
        assert response.status_code == 204
        assert response.content == b""

    def test_status_ellipsis_200(self):
        response = client.get("/status_ellipsis?code=200")
        assert response.status_code == 200
        assert response.json() == {"id": 1, "name": "John"}

    def test_status_ellipsis_fallback(self):
        response = client.get("/status_ellipsis?code=500")
        assert response.status_code == 500
        assert response.json() == {"detail": "fallback"}

    def test_status_code_groups_200(self):
        response = client.get("/status_code_groups?code=200")
        assert response.status_code == 200
        assert response.json() == {"id": 1, "name": "John"}

    def test_status_code_groups_201(self):
        response = client.get("/status_code_groups?code=201")
        assert response.status_code == 201
        assert response.json() == {"id": 1, "name": "John"}

    def test_status_code_groups_300(self):
        response = client.get("/status_code_groups?code=300")
        assert response.status_code == 300
        assert response.json() == {"detail": "redirect"}

    def test_status_wrapping_model_instance(self):
        response = client.get("/status_model_instance")
        assert response.status_code == 201
        assert response.json() == {"id": 1, "name": "John"}


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/model_instance", 200),
        ("/model_subclass", 200),
        ("/dict_result", 200),
        ("/union_response?q=1", 200),
        ("/list_response", 200),
        ("/status_model_instance", 201),
    ],
)
def test_response_runs_declared_model_validation_once(path, status, monkeypatch):
    validated = []
    monkeypatch.setattr(
        UserOut, "record_validation", lambda self: validated.append(self.id)
    )
    response = client.get(path)
    assert response.status_code == status
    user = {"id": 1, "name": "John"}
    assert response.json() == ([user] if path == "/list_response" else user)
    assert validated == [1]


def test_by_alias_serialization():
    response = client.get("/by_alias_response")
    assert response.status_code == 200
    assert response.json() == {"userName": "Alice"}
