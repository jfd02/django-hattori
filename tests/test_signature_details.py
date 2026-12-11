import typing

import pytest

from hattori.signature.details import is_collection_type
from hattori.signature.utils import make_forwardref


@pytest.mark.parametrize(
    ("annotation", "expected"),
    [
        pytest.param(list, True, id="true_for_typing_List"),
        pytest.param(list, True, id="true_for_native_list"),
        pytest.param(set, True, id="true_for_typing_Set"),
        pytest.param(set, True, id="true_for_native_set"),
        pytest.param(tuple, True, id="true_for_typing_Tuple"),
        pytest.param(tuple, True, id="true_for_native_tuple"),
        pytest.param(
            typing.Optional[list[str]],  # noqa: UP045 — intentionally tests typing.Optional
            True,
            id="true_for_optional_list",
        ),
        pytest.param(
            type("Custom", (), {}),
            False,
            id="false_for_custom_type_without_typing_origin",
        ),
        pytest.param(
            object(), False, id="false_for_custom_instance_without_typing_origin"
        ),
        pytest.param(
            typing.NewType("SomethingNew", str),
            False,
            id="false_for_instance_without_typing_origin",
        ),
        pytest.param(list[int], True, id="true_for_parameterized_native_list"),
        pytest.param(set[int], True, id="true_for_parameterized_native_set"),
        pytest.param(tuple[int], True, id="true_for_parameterized_native_tuple"),
    ],
)
def test_is_collection_type_returns(annotation: typing.Any, expected: bool):
    assert is_collection_type(annotation) is expected


def test_forward_references_use_the_view_namespace_and_defer_missing_names():
    annotation = "list['Payload']"
    assert make_forwardref(annotation, {}) == typing.ForwardRef(annotation)
    assert make_forwardref(annotation, {"Payload": int}) == list[int]
    assert make_forwardref("None", {}) is type(None)
