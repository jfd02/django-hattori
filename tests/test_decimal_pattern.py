"""A decimal's schema documents which strings it accepts.

Pydantic 2.14 stopped adding this pattern by default. The spec keeps it, so a
client reads the same digit limits the API validates.
"""

import re
import string
from decimal import Decimal
from typing import Annotated

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from pydantic import BaseModel, Field, TypeAdapter, ValidationError

from hattori import Body, HattoriAPI, Schema
from hattori.testing import TestClient
from tests.openapi_contract import export_contract, resolve, validate_response

Amount = Annotated[Decimal, Field(max_digits=6, decimal_places=2)]


class Payment(Schema):
    amount: Amount
    rate: Decimal


api = HattoriAPI()


@api.post("/payments")
def pay(request, body: Body[Payment]) -> Payment:
    return body


def _properties() -> dict:
    document = api.get_openapi_schema()
    body = document["paths"]["/api/payments"]["post"]["requestBody"]
    ref = body["content"]["application/json"]["schema"]["$ref"]
    return resolve(document, ref)["properties"]


def test_constrained_decimal_documents_its_pattern():
    pattern = _properties()["amount"]["pattern"]

    assert re.search(pattern, "1234.56")
    assert not re.search(pattern, "12345.6")
    assert not re.search(pattern, "1.234")


def test_unconstrained_decimal_documents_its_pattern():
    pattern = _properties()["rate"]["pattern"]

    assert re.search(pattern, "-0.000001")
    assert re.search(pattern, "1e5")
    assert not re.search(pattern, "1.2.3")


@st.composite
def fixed_point_strings(draw: st.DrawFn) -> str:
    sign = draw(st.sampled_from(["", "-", "+"]))
    integer = draw(st.text(alphabet=string.digits, min_size=1, max_size=8))
    fraction = draw(st.text(alphabet=string.digits, min_size=0, max_size=4))
    return f"{sign}{integer}.{fraction}" if fraction else f"{sign}{integer}"


@example(value="0001234.5600")
@example(value="NaN")
@given(value=st.one_of(fixed_point_strings(), st.sampled_from(["Infinity", "-", "."])))
def test_pattern_agrees_with_validation(value: str) -> None:
    try:
        TypeAdapter(Amount).validate_python(value)
        accepted = True
    except ValidationError:
        accepted = False

    pattern = Payment.json_schema()["properties"]["amount"]["pattern"]
    assert bool(re.search(pattern, value)) == accepted


def test_decimal_contract_is_symmetric():
    document = export_contract(api)
    operation = document["paths"]["/api/payments"]["post"]
    for body in (operation["requestBody"], operation["responses"]["200"]):
        ref = body["content"]["application/json"]["schema"]["$ref"]
        properties = resolve(document, ref)["properties"]
        for field in properties.values():
            assert field["type"] == "string"
            assert "anyOf" not in field
    data = {"amount": "19.90", "rate": "1.0000000000000000000001"}
    response = TestClient(api).post("/payments", json=data)
    assert response.status_code == 200
    assert response.json() == data
    validate_response(document, "/api/payments", response, method="post")


@pytest.mark.parametrize("value", [2, 1.25, "1.234"])
def test_decimal_body_checks_type_and_digit_limits(value):
    response = TestClient(api).post("/payments", json={"amount": value, "rate": "2"})
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "amount"]


def test_decimal_in_nested_plain_model_only_changes_body_validation():
    class Entry(BaseModel):
        price: Decimal | None = Field(alias="unitPrice")
        count: int
        weight: float

    api = HattoriAPI()

    @api.post("/orders")
    def order(request, items: Body[list[Entry]]) -> list[Entry]:
        return items

    client = TestClient(api)
    row = {"unitPrice": 2.5, "count": 2, "weight": 0.5}
    bad = client.post("/orders", json=[row])
    assert bad.status_code == 422
    assert bad.json()["detail"][0]["loc"] == ["body", 0, "unitPrice"]
    assert Entry.model_validate(row).price == Decimal("2.5")
    sent = [{**row, "unitPrice": price} for price in (None, "2.5000")]
    good = client.post("/orders", json=sent)
    assert good.status_code == 200
    assert good.json() == [
        {"price": r["unitPrice"], "count": 2, "weight": 0.5} for r in sent
    ]


def test_decimal_rules_follow_recursive_references_and_explicit_numeric_unions():
    type Amounts = dict[str, Decimal]

    class Line(Schema):
        prices: Amounts
        quantity: Decimal | int
        children: list[Line] = []

    api = HattoriAPI()

    @api.post("/line")
    def line(request, data: Body[Line]) -> Line:
        return data

    client = TestClient(api)
    item = {"prices": {"cost": "0.1500"}, "quantity": 3}
    good = client.post("/line", json=item)
    assert good.status_code == 200
    assert good.json() == {**item, "children": []}
    child = {**item, "prices": {"cost": 0.15}}
    bad = client.post("/line", json={**item, "children": [child]})
    assert bad.status_code == 422
    assert bad.json()["detail"][0]["loc"] == ["body", "children", 0, "prices", "cost"]


def test_patch_decimal_fields_keep_the_string_requirement():
    from hattori import PatchDict

    api = HattoriAPI()

    @api.patch("/payment")
    def update(request, changes: PatchDict[Payment]) -> dict:
        return changes

    client = TestClient(api)
    assert client.patch("/payment", json={}).json() == {}
    assert client.patch("/payment", json={"amount": "3.50"}).json() == {
        "amount": "3.50"
    }
    assert client.patch("/payment", json={"amount": 3.5}).status_code == 422
