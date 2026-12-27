"""手写 JSON Schema 参数校验器（ADR-0003）。

覆盖工具参数所需的 JSON Schema 核心子集：
``type``（含联合类型）、``required``、``properties``、``additionalProperties``、
``enum``、``minLength`` / ``maxLength``、``minimum`` / ``maximum`` /
``exclusiveMinimum`` / ``exclusiveMaximum``、``items`` / ``minItems`` / ``maxItems``。

特别避开两个 Python 常见陷阱：
1. ``isinstance(True, int)`` 为 ``True``——必须把 ``bool`` 严格排除在 ``integer`` / ``number`` 之外；
2. ``True == 1`` / ``False == 0``——校验 ``enum`` 时不能直接用 ``value in enum``，
   必须区分布尔值与数字。
"""

from __future__ import annotations

import math
from typing import Any, TypeGuard

__all__ = [
    "ANNOTATION_KEYWORDS",
    "SUPPORTED_KEYWORDS",
    "VALIDATION_KEYWORDS",
    "unsupported_keywords",
    "validate_args",
]


#: 校验器**真正会读**的关键字（``_validate_node`` 里逐一处理）。
VALIDATION_KEYWORDS: frozenset[str] = frozenset(
    {
        "type", "required", "properties", "additionalProperties", "enum",
        "minLength", "maxLength", "minimum", "maximum",
        "exclusiveMinimum", "exclusiveMaximum",
        "items", "minItems", "maxItems",
    }
)

#: 注解类关键字：不影响校验结果，允许出现（说明书里写给人看的）。
ANNOTATION_KEYWORDS: frozenset[str] = frozenset(
    {"description", "title", "default", "examples", "$schema", "$comment"}
)

#: 校验器认识的关键字。**其余一律算"不支持"**——外部 schema（如 MCP 服务器给的）
#: 用到了不认识的关键字时必须明确报错，不能静默放过：静默放过等于模型看到一份
#: 与实际校验行为不符的说明书（M6-12）。
#:
#: ``VALIDATION_KEYWORDS`` 与 ``_validate_node`` 实际读的关键字必须**逐个对应**——
#: 有元测试守这条（`tests/test_m6_review_fixes.py`）：白名单里列了而校验器不读，
#: 等于告诉模型"这个约束有效"而实际不校验。
SUPPORTED_KEYWORDS: frozenset[str] = VALIDATION_KEYWORDS | ANNOTATION_KEYWORDS


def unsupported_keywords(schema: Any, *, path: str = "$") -> list[str]:
    """列出 schema 里校验器**不认识**的关键字（递归进 ``properties`` / ``items``）。

    Returns:
        形如 ``"$.properties.path.oneOf"`` 的路径列表；空列表 = 全认识。
    """
    problems: list[str] = []
    _collect_unsupported(schema, path, problems)
    return problems


def _collect_unsupported(schema: Any, path: str, problems: list[str]) -> None:
    if not isinstance(schema, dict):
        return
    for key in schema:
        if key not in SUPPORTED_KEYWORDS:
            problems.append(f"{path}.{key}")
    properties = schema.get("properties")
    if isinstance(properties, dict):
        for name, sub in properties.items():
            _collect_unsupported(sub, f"{path}.properties.{name}", problems)
    items = schema.get("items")
    if isinstance(items, dict):
        _collect_unsupported(items, f"{path}.items", problems)
    elif isinstance(items, list):
        # 元组形式（draft-07 的 items: [...]）校验器不支持——报出来，别当没看见
        problems.append(f"{path}.items[]（数组形式不支持）")
    additional = schema.get("additionalProperties")
    if isinstance(additional, dict):
        _collect_unsupported(additional, f"{path}.additionalProperties", problems)


def validate_args(value: Any, schema: dict[str, Any]) -> list[str]:
    """按给定 JSON Schema 校验参数值，返回人类与模型皆可读的错误列表（空列表 = 通过）。"""
    errors: list[str] = []
    _validate_node(value, schema, "$", errors)
    return errors


def _json_type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return _is_int(value)
    if expected == "number":
        return _is_number(value)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, dict)
    return True


def _json_equal(left: Any, right: Any) -> bool:
    """JSON 语义相等：避免 Python 中 ``True == 1``、``False == 0`` 的误判。"""
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _json_equal(left[k], right[k]) for k in left
        )
    return bool(left == right)


def _validate_node(
    value: Any, schema: dict[str, Any], path: str, errors: list[str]
) -> None:
    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        if not _matches_type(value, expected_type):
            errors.append(f"{path}: 期望 {expected_type}，实际为 {_json_type_name(value)}")
            return
    elif isinstance(expected_type, list):
        allowed = [t for t in expected_type if isinstance(t, str)]
        if allowed and not any(_matches_type(value, t) for t in allowed):
            joined = " | ".join(allowed)
            errors.append(f"{path}: 期望 {joined}，实际为 {_json_type_name(value)}")
            return

    if "enum" in schema and isinstance(schema["enum"], list):
        if not any(_json_equal(value, candidate) for candidate in schema["enum"]):
            errors.append(f"{path}: 取值 {value!r} 不在允许列表 {schema['enum']!r} 中")
            return

    if isinstance(value, str):
        min_len = schema.get("minLength")
        if _is_int(min_len) and len(value) < min_len:
            errors.append(f"{path}: 字符串长度不能小于 {min_len}（当前 {len(value)}）")
        max_len = schema.get("maxLength")
        if _is_int(max_len) and len(value) > max_len:
            errors.append(f"{path}: 字符串长度不能大于 {max_len}（当前 {len(value)}）")

    elif _is_number(value):
        minimum = schema.get("minimum")
        if _is_number(minimum) and value < minimum:
            errors.append(f"{path}: 数值不能小于 {minimum}（当前 {value}）")
        maximum = schema.get("maximum")
        if _is_number(maximum) and value > maximum:
            errors.append(f"{path}: 数值不能大于 {maximum}（当前 {value}）")
        ex_min = schema.get("exclusiveMinimum")
        if _is_number(ex_min) and value <= ex_min:
            errors.append(f"{path}: 数值必须大于 {ex_min}（当前 {value}）")
        ex_max = schema.get("exclusiveMaximum")
        if _is_number(ex_max) and value >= ex_max:
            errors.append(f"{path}: 数值必须小于 {ex_max}（当前 {value}）")

    elif isinstance(value, list):
        min_items = schema.get("minItems")
        if _is_int(min_items) and len(value) < min_items:
            errors.append(f"{path}: 数组元素不能少于 {min_items} 个（当前 {len(value)}）")
        max_items = schema.get("maxItems")
        if _is_int(max_items) and len(value) > max_items:
            errors.append(f"{path}: 数组元素不能多于 {max_items} 个（当前 {len(value)}）")
        items_schema = schema.get("items")
        if isinstance(items_schema, dict):
            for idx, item in enumerate(value):
                _validate_node(item, items_schema, f"{path}[{idx}]", errors)

    elif isinstance(value, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for key in required:
                if isinstance(key, str) and key not in value:
                    errors.append(f"{path}.{key}: 缺少必填参数")

        properties = schema.get("properties")
        prop_map = properties if isinstance(properties, dict) else {}
        additional = schema.get("additionalProperties", True)

        for key, item in value.items():
            if not isinstance(key, str):
                errors.append(f"{path}: 对象键名必须是字符串，实际为 {_json_type_name(key)}")
                continue
            child_path = f"{path}.{key}"
            if key in prop_map and isinstance(prop_map[key], dict):
                _validate_node(item, prop_map[key], child_path, errors)
            elif additional is False:
                errors.append(f"{child_path}: 不允许的额外参数")
            elif isinstance(additional, dict):
                _validate_node(item, additional, child_path, errors)
