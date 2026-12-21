"""手写 JSON Schema 参数校验器（meteor.tools.validate）的单元测试。"""

from __future__ import annotations

import math

import pytest

from meteor.tools.validate import validate_args


class TestBasicTypes:
    @pytest.mark.parametrize(
        ("schema_type", "good", "bad"),
        [
            ("string", "hello", 123),
            ("integer", 42, 3.14),
            ("number", 3.14, "3.14"),
            ("number", 42, "42"),
            ("boolean", True, 1),
            ("array", [1, 2], {"a": 1}),
            ("object", {"a": 1}, [1, 2]),
            ("null", None, ""),
        ],
    )
    def test_primitive_types(self, schema_type: str, good: object, bad: object) -> None:
        schema = {"type": schema_type}
        assert validate_args(good, schema) == []
        errors = validate_args(bad, schema)
        assert len(errors) == 1
        assert schema_type in errors[0]

    def test_bool_is_not_integer_or_number(self) -> None:
        """Python 经典陷阱：isinstance(True, int) 为 True，校验器必须严格区分。"""
        for value in (True, False):
            int_errors = validate_args(value, {"type": "integer"})
            num_errors = validate_args(value, {"type": "number"})
            assert len(int_errors) == 1 and "boolean" in int_errors[0]
            assert len(num_errors) == 1 and "boolean" in num_errors[0]

    def test_non_finite_float_rejected_as_number(self) -> None:
        for bad in (math.nan, math.inf, -math.inf):
            errors = validate_args(bad, {"type": "number"})
            assert len(errors) == 1

    def test_union_type(self) -> None:
        schema = {"type": ["string", "null"]}
        assert validate_args("abc", schema) == []
        assert validate_args(None, schema) == []
        errors = validate_args(123, schema)
        assert len(errors) == 1
        assert "string | null" in errors[0]


class TestConstraints:
    def test_enum_distinguishes_bool_and_int(self) -> None:
        """JSON 语义中 True != 1、False != 0。"""
        schema = {"enum": [0, 1, "auto"]}
        assert validate_args(0, schema) == []
        assert validate_args(1, schema) == []
        assert validate_args("auto", schema) == []
        assert len(validate_args(True, schema)) == 1
        assert len(validate_args(False, schema)) == 1

    def test_string_length_bounds(self) -> None:
        schema = {"type": "string", "minLength": 2, "maxLength": 4}
        assert validate_args("ab", schema) == []
        assert validate_args("abcd", schema) == []
        assert any("小于 2" in e for e in validate_args("a", schema))
        assert any("大于 4" in e for e in validate_args("abcde", schema))

    def test_number_range_bounds(self) -> None:
        schema = {
            "type": "number",
            "minimum": 1,
            "maximum": 10,
        }
        assert validate_args(1, schema) == []
        assert validate_args(10, schema) == []
        assert any("小于 1" in e for e in validate_args(0.9, schema))
        assert any("大于 10" in e for e in validate_args(10.1, schema))

        exclusive = {
            "type": "number",
            "exclusiveMinimum": 0,
            "exclusiveMaximum": 5,
        }
        assert validate_args(0.1, exclusive) == []
        assert any("必须大于 0" in e for e in validate_args(0, exclusive))
        assert any("必须小于 5" in e for e in validate_args(5, exclusive))

    def test_array_items_and_length(self) -> None:
        schema = {
            "type": "array",
            "minItems": 1,
            "maxItems": 3,
            "items": {"type": "integer", "minimum": 0},
        }
        assert validate_args([0, 5], schema) == []
        assert any("少于 1" in e for e in validate_args([], schema))
        assert any("多于 3" in e for e in validate_args([1, 2, 3, 4], schema))
        errors = validate_args([1, -2, "x"], schema)
        assert any("$[1]" in e for e in errors)
        assert any("$[2]" in e for e in errors)


class TestObjectsAndNestedPaths:
    def test_required_properties_and_additional_false(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "path": {"type": "string", "minLength": 1},
                "offset": {"type": "integer", "minimum": 1},
            },
            "required": ["path"],
            "additionalProperties": False,
        }
        assert validate_args({"path": "README.md"}, schema) == []
        assert validate_args({"path": "README.md", "offset": 10}, schema) == []

        missing = validate_args({"offset": 1}, schema)
        assert any("$.path" in e and "必填" in e for e in missing)

        extra = validate_args({"path": "a.py", "unknown": 1}, schema)
        assert any("$.unknown" in e and "额外" in e for e in extra)

    def test_additional_properties_schema(self) -> None:
        schema = {
            "type": "object",
            "additionalProperties": {"type": "string"},
        }
        assert validate_args({"ENV_A": "1", "ENV_B": "2"}, schema) == []
        errors = validate_args({"ENV_A": 123}, schema)
        assert any("$.ENV_A" in e for e in errors)

    def test_nested_object_and_array_error_path(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "tasks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"retries": {"type": "integer", "minimum": 0}},
                        "required": ["retries"],
                    },
                }
            },
            "required": ["tasks"],
        }
        errors = validate_args({"tasks": [{"retries": 1}, {"retries": True}]}, schema)
        assert len(errors) == 1
        assert "$.tasks[1].retries" in errors[0]
