"""剧本：假模型每一步该回什么。

剧本是一个 JSON 数组，**第 N 项对应第 N 个请求**。这个模块只有纯函数和不可变数据，
不碰网络、不起线程，所以可以脱离服务器单独测试。

剧本格式::

    [
      {"tool_calls": [{"name": "bash", "arguments": {"command": "ls -1"}}]},
      {"text": "目录里有一个 notes.md。"}
    ]

每一项的 ``tool_calls[].arguments`` 可以写成对象（推荐，清晰），
也可以写成 JSON 字符串（和真实 API 一致）；加载时统一成字符串。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ScriptExhausted(RuntimeError):
    """剧本用完了：收到的请求比剧本里的条目多。"""


@dataclass(frozen=True)
class ScriptStep:
    """剧本里的一步：一次回复。

    Attributes:
        text: 回复的文本内容（assistant message 的 content）。
        tool_calls: 模型请求调用的工具，每项是 Chat Completions 的 tool_call 对象。
        finish_reason: 结束原因。"tool_calls" 表示想调工具，"stop" 表示说完了，
            "length" 表示撞到输出上限被截断。为 None 时按 tool_calls 自动推导。
    """

    text: str = ""
    tool_calls: tuple[dict[str, Any], ...] = ()
    finish_reason: str | None = None

    def resolved_finish_reason(self) -> str:
        """结束原因：剧本写了的用剧本的，否则按有没有工具调用推导。"""
        if self.finish_reason is not None:
            return self.finish_reason
        return "tool_calls" if self.tool_calls else "stop"


def load_script(path: str | Path) -> list[ScriptStep]:
    """从 JSON 文件读剧本。

    Raises:
        ValueError: 剧本不是数组、某一项不是对象、或者用了本版本不支持的类型。
        json.JSONDecodeError: 文件不是合法 JSON。
    """
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return parse_script(raw)


def parse_script(raw: Any) -> list[ScriptStep]:
    """把已经读进内存的剧本（任意 JSON 值）解析成步骤列表。

    拆出来是为了让测试不必写临时文件——直接传 Python 对象就行。
    """
    if not isinstance(raw, list):
        raise ValueError("剧本必须是 JSON 数组")

    steps: list[ScriptStep] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"剧本第 {index + 1} 项必须是对象")
        if "type" in item and item["type"] != "reply":
            raise ValueError(f"剧本第 {index + 1} 项的类型 {item['type']!r} 本版本尚未支持")

        calls: list[dict[str, Any]] = []
        for position, call in enumerate(item.get("tool_calls") or []):
            if not isinstance(call, dict) or "name" not in call:
                raise ValueError(f"剧本第 {index + 1} 项的第 {position + 1} 个工具调用必须是有 name 的对象")
            args = call.get("arguments", {})
            if not isinstance(args, str):  # 写成对象时，转成 API 那样的 JSON 字符串
                args = json.dumps(args, ensure_ascii=False)
            calls.append(
                {
                    "id": call.get("id") or f"call_{index + 1}_{position + 1}",
                    "type": "function",
                    "function": {"name": call["name"], "arguments": args},
                }
            )
        steps.append(
            ScriptStep(
                text=item.get("text", ""),
                tool_calls=tuple(calls),
                finish_reason=item.get("finish_reason"),
            )
        )
    return steps
