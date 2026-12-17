from typing import Any

from hattori.params import P
from hattori.params.models import ParamBinding, ParamModel


class _NestedParamModel(ParamModel):
    outer: dict[str, Any]
    leaf: int | None

    _binding = ParamBinding(
        flatten_map={
            "foo": ("outer", "foo"),
            "bar": ("outer", "bar"),
            "leaf": ("leaf",),
        }
    )


def test_map_data_paths_creates_parent_for_missing_nested_values():
    assert _NestedParamModel._map_data_paths({}) == {"outer": {}}


def test_map_data_paths_sets_values_when_present():
    data = _NestedParamModel._map_data_paths({"foo": 1, "leaf": 2})
    assert data == {"outer": {"foo": 1}, "leaf": 2}


def test_p_keeps_shared_defaults_and_explicit_extra_options():
    options = P(alias="count", validation_alias="n", explode=False)
    assert options["alias"] == "count"
    assert options["validation_alias"] == "n"
    assert options["explode"] is False
    assert options["description"] is None
    assert options["include_in_schema"] is True
    assert "explode" not in P()
