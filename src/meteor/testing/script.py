"""剧本：假模型每一步该回什么。

剧本是一个 JSON 数组，**第 N 项对应第 N 个请求**。这个模块只有纯函数和不可变数据，
不碰网络、不起线程，所以可以脱离服务器单独测试。

剧本格式——正常回复::

    [
      {"tool_calls": [{"name": "bash", "arguments": {"command": "ls -1"}}]},
      {"text": "目录里有一个 notes.md。"}
    ]

每一项的 ``tool_calls[].arguments`` 可以写成对象（推荐，清晰），
也可以写成 JSON 字符串（和真实 API 一致）；加载时统一成字符串。
可选的 ``usage`` 字段允许覆盖假模型自动估算的用量与缓存拆分。

剧本格式——故障（用来测 harness 的容错）::

    {"type": "fault", "fault": "timeout", "seconds": 5}
    {"type": "fault", "fault": "http_error", "status": 429, "headers": {"Retry-After": "1"}}
    {"type": "fault", "fault": "empty_reply"}
    {"type": "fault", "fault": "truncated"}
    {"type": "fault", "fault": "malformed_stream"}
    {"type": "fault", "fault": "stream_cut"}
    {"type": "fault", "fault": "empty_stream"}
    {"type": "fault", "fault": "connection_reset"}
    {"type": "fault", "fault": "retry_after"}

九种故障模拟什么、哪个阶段用，见 `docs/30-guide/testing.md`。
故障项可带 ``"times": N``：解析时展开成连续 N 条同样的故障（重试测试用）。

导出与自检：从抓包反推剧本（`export_script`），并检查往返有没有信息损失
（`roundtrip_check`）。M0 产出的场景因此能被 M1 的循环直接复用。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class ScriptExhausted(RuntimeError):
    """剧本用完了：收到的请求比剧本里的条目多。"""


#: 九种故障的名字。
FAULTS = (
    "timeout",
    "http_error",
    "empty_reply",
    "truncated",
    "malformed_stream",
    "stream_cut",
    "empty_stream",
    "connection_reset",
    "retry_after",
)

#: truncated 故障默认的残缺参数（未闭合的 JSON 字符串）。
DEFAULT_TRUNCATED_ARGUMENTS = '{"command": "ls -1 && wc'

#: retry_after 故障默认的响应头。
DEFAULT_RETRY_AFTER_HEADERS: dict[str, str] = {"Retry-After": "1"}


@dataclass(frozen=True)
class FaultStep:
    """剧本里的一步：一次故障。

    Attributes:
        fault: 故障类型，取值见 FAULTS。
        status: 仅 http_error / retry_after 用——返回的 HTTP 状态码。
            默认 0 表示按故障类型取默认（http_error 500、retry_after 429）；
            显式给 500 / 503 等值会被原样保留。
        seconds: 仅 timeout 用——挂住多久（秒）。
        body: 仅 http_error / retry_after 用——响应体；为 None 时用默认错误体。
        headers: 仅 http_error / retry_after 用——响应头（如 ``Retry-After``）。
        times: 仅解析时用——展开成连续 N 条同样的故障（解析产物里恒为 1）。
        tool_name / arguments_raw: 仅 truncated 用——残缺工具调用的名称与参数。
    """

    fault: str
    status: int = 0
    seconds: float = 30.0
    body: dict[str, Any] | None = None
    headers: dict[str, str] | None = None
    times: int = 1
    tool_name: str = "bash"
    arguments_raw: str = DEFAULT_TRUNCATED_ARGUMENTS

    def __post_init__(self) -> None:
        if self.fault not in FAULTS:
            raise ValueError(f"故障 {self.fault!r} 不认识；可用：{FAULTS}")
        if not isinstance(self.times, int) or isinstance(self.times, bool) or self.times < 1:
            raise ValueError(f"times 必须是正整数，实际为 {self.times!r}")
        if self.headers is not None:
            if not (
                isinstance(self.headers, dict)
                and all(
                    isinstance(k, str) and isinstance(v, str)
                    for k, v in self.headers.items()
                )
            ):
                raise ValueError("headers 必须是字符串到字符串的对象")
            object.__setattr__(self, "headers", dict(self.headers))
        if self.status == 0:
            object.__setattr__(self, "status", 429 if self.fault == "retry_after" else 500)
        elif not 100 <= self.status <= 599:
            raise ValueError(f"status 必须在 100–599 之间，实际为 {self.status!r}")
        if self.fault == "retry_after" and self.headers is None:
            object.__setattr__(self, "headers", dict(DEFAULT_RETRY_AFTER_HEADERS))


@dataclass(frozen=True)
class ScriptStep:
    """剧本里的一步：一次回复。

    Attributes:
        text: 回复的文本内容（assistant message 的 content）。
        reasoning: 可选的推理/思考文本（对应 DeepSeek 的 reasoning_content）。
        tool_calls: 模型请求调用的工具，每项是 Chat Completions 的 tool_call 对象。
        finish_reason: 结束原因。"tool_calls" 表示想调工具，"stop" 表示说完了，
            "length" 表示撞到输出上限被截断。为 None 时按 tool_calls 自动推导。
        usage: 可选的用量覆盖（如指定 prompt_tokens 或 cached_tokens），
            为 None 时由假模型按前缀匹配自动估算。
    """

    text: str = ""
    reasoning: str = ""
    tool_calls: tuple[dict[str, Any], ...] = ()
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None

    def resolved_finish_reason(self) -> str:
        """结束原因：剧本写了的用剧本的，否则按有没有工具调用推导。"""
        if self.finish_reason is not None:
            return self.finish_reason
        return "tool_calls" if self.tool_calls else "stop"


def load_script(path: str | Path) -> list[ScriptStep | FaultStep]:
    """从 JSON 文件读剧本。

    Raises:
        ValueError: 剧本不是数组、某一项不是对象、或者用了本版本不支持的类型。
        json.JSONDecodeError: 文件不是合法 JSON。
    """
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return parse_script(raw)


def parse_replies(raw: Any) -> list[ScriptStep]:
    """解析一份**只含正常回复**的剧本。

    测试里大多数时候只需要回复，不需要故障；这个函数省掉调用方判类型的麻烦。
    剧本里出现故障步骤时会报错。
    """
    steps = parse_script(raw)
    for index, step in enumerate(steps):
        if isinstance(step, FaultStep):
            raise ValueError(f"剧本第 {index + 1} 项是故障 {step.fault!r}；这个函数只接受正常回复")
    return [step for step in steps if isinstance(step, ScriptStep)]


def parse_script(raw: Any) -> list[ScriptStep | FaultStep]:
    """把已经读进内存的剧本（任意 JSON 值）解析成步骤列表。

    拆出来是为了让测试不必写临时文件——直接传 Python 对象就行。
    """
    if not isinstance(raw, list):
        raise ValueError("剧本必须是 JSON 数组")

    steps: list[ScriptStep | FaultStep] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"剧本第 {index + 1} 项必须是对象")

        if item.get("type") == "fault":
            name = item.get("fault")
            if name not in FAULTS:
                raise ValueError(f"剧本第 {index + 1} 项的故障 {name!r} 不认识；可用：{FAULTS}")
            body = item.get("body")
            if body is not None and not isinstance(body, dict):
                raise ValueError(f"剧本第 {index + 1} 项的 body 必须是对象")
            headers = item.get("headers")
            if headers is not None and not (
                isinstance(headers, dict)
                and all(isinstance(k, str) and isinstance(v, str) for k, v in headers.items())
            ):
                raise ValueError(f"剧本第 {index + 1} 项的 headers 必须是字符串到字符串的对象")
            times = item.get("times", 1)
            if not isinstance(times, int) or isinstance(times, bool) or times < 1:
                raise ValueError(f"剧本第 {index + 1} 项的 times 必须是正整数")
            raw_status = item.get("status")
            try:
                status = 0 if raw_status is None else int(raw_status)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"剧本第 {index + 1} 项的 status 必须是整数，实际为 {raw_status!r}"
                ) from exc
            raw_seconds = item.get("seconds", 30.0)
            try:
                seconds = float(raw_seconds)
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"剧本第 {index + 1} 项的 seconds 必须是数字，实际为 {raw_seconds!r}"
                ) from exc
            tool_name = item.get("tool_name", "bash")
            if not isinstance(tool_name, str):
                raise ValueError(f"剧本第 {index + 1} 项的 tool_name 必须是字符串")
            arguments_raw = item.get("arguments_raw", DEFAULT_TRUNCATED_ARGUMENTS)
            if not isinstance(arguments_raw, str):
                raise ValueError(f"剧本第 {index + 1} 项的 arguments_raw 必须是字符串")
            fault_step = FaultStep(
                fault=name,
                status=status,
                seconds=seconds,
                body=body,
                headers=dict(headers) if headers is not None else None,
                tool_name=tool_name,
                arguments_raw=arguments_raw,
            )
            steps.extend(fault_step for _ in range(times))
            continue
        if "type" in item and item["type"] != "reply":
            raise ValueError(f"剧本第 {index + 1} 项的类型 {item['type']!r} 本版本尚未支持")

        usage = item.get("usage")
        if usage is not None and not isinstance(usage, dict):
            raise ValueError(f"剧本第 {index + 1} 项的 usage 必须是对象")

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
                reasoning=item.get("reasoning", ""),
                tool_calls=tuple(calls),
                finish_reason=item.get("finish_reason"),
                usage=usage,
            )
        )
    return steps


# --------------------------------------------------------------------------- #
# 导出与往返自检
# --------------------------------------------------------------------------- #


def export_script(captures: list[Any]) -> list[dict[str, Any]]:
    """从抓包反推剧本：每个请求的回复变成一步。

    抓包里的 reply 字段结构是 ``{"choices": [{"message": {...}, "finish_reason": ...}]}``，
    故障时是 ``{"fault": "...", ...}``。两种都要无损导出。

    Raises:
        ValueError: 抓包里的故障名不认识——不能悄悄导出成正常回复。
    """
    exported: list[dict[str, Any]] = []
    for position, capture in enumerate(captures):
        reply = getattr(capture, "reply", {})
        fault = reply.get("fault")
        if fault is not None:
            if fault not in FAULTS:
                raise ValueError(f"第 {position + 1} 条抓包的故障 {fault!r} 不认识；可用：{FAULTS}")
            fault_step: dict[str, Any] = {"type": "fault", "fault": fault}
            if "status" in reply and reply["status"] is not None:
                fault_step["status"] = reply["status"]
            if "seconds" in reply and reply["seconds"] is not None:
                fault_step["seconds"] = reply["seconds"]
            if "body" in reply and reply["body"] is not None:
                fault_step["body"] = reply["body"]
            if "headers" in reply and reply["headers"] is not None:
                fault_step["headers"] = dict(reply["headers"])
            if "tool_name" in reply and reply["tool_name"] is not None:
                fault_step["tool_name"] = reply["tool_name"]
            if "arguments_raw" in reply and reply["arguments_raw"] is not None:
                fault_step["arguments_raw"] = reply["arguments_raw"]
            exported.append(fault_step)
            continue

        choices = reply.get("choices") or [{}]
        choice = choices[0]
        message = choice.get("message", {})

        step: dict[str, Any] = {}
        content = message.get("content")
        if content:
            step["text"] = content

        reasoning = message.get("reasoning_content")
        if reasoning:
            step["reasoning"] = reasoning

        calls = message.get("tool_calls") or []
        if calls:
            step["tool_calls"] = [
                {
                    "id": call.get("id"),
                    "name": call.get("function", {}).get("name"),
                    "arguments": call.get("function", {}).get("arguments", "{}"),
                }
                for call in calls
            ]

        # stop 与 tool_calls 是推导出来的，不必写进剧本；其他值（length）必须保留。
        finish = choice.get("finish_reason")
        derived = "tool_calls" if calls else "stop"
        if finish and finish != derived:
            step["finish_reason"] = finish

        exported.append(step)
    return exported


def write_script(steps: list[dict[str, Any]], path: str | Path) -> None:
    """把剧本写成 JSON 文件（缩进，便于人读和 diff）。"""
    Path(path).write_text(
        json.dumps(steps, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def roundtrip_check(
    captures: list[Any], script: Sequence[ScriptStep | FaultStep] | None = None
) -> list[str]:
    """检查剧本与抓包是否一致。

    两种用法：

    * **不传 script**：把抓包导出成剧本再解析回来，检查往返有没有信息损失；
    * **传 script**：拿给定的剧本与抓包逐条比对，检查两者是否匹配
      （剧本改了、抓包没重跑，或者反之）。

    Returns:
        问题描述的列表；空列表表示一致。
    """
    problems: list[str] = []

    if script is None:
        try:
            reparsed = parse_script(export_script(captures))
        except ValueError as exc:
            return [f"导出失败：{exc}"]
    else:
        reparsed = script
        if len(reparsed) != len(captures):
            problems.append(f"剧本 {len(reparsed)} 步，但抓包有 {len(captures)} 条")

    for position, (capture, step) in enumerate(zip(captures, reparsed), 1):
        reply = getattr(capture, "reply", {})
        fault = reply.get("fault")

        if isinstance(step, FaultStep):
            if fault != step.fault:
                problems.append(f"第 {position} 条：故障 {fault!r} 往返后变成 {step.fault!r}")
                continue
            if step.fault in ("http_error", "retry_after"):
                if "status" in reply and int(reply["status"]) != step.status:
                    problems.append(
                        f"第 {position} 条：故障状态码 {reply['status']!r} 往返后变成 {step.status!r}"
                    )
                if "body" in reply and reply.get("body") != step.body:
                    problems.append(
                        f"第 {position} 条：故障响应体 {reply.get('body')!r} 往返后变成 {step.body!r}"
                    )
                if "headers" in reply and reply.get("headers") != step.headers:
                    problems.append(
                        f"第 {position} 条：响应头 {reply.get('headers')!r} 往返后变成 {step.headers!r}"
                    )
            elif step.fault == "timeout":
                if "seconds" in reply and float(reply["seconds"]) != step.seconds:
                    problems.append(
                        f"第 {position} 条：超时秒数 {reply['seconds']!r} 往返后变成 {step.seconds!r}"
                    )
            elif step.fault == "truncated":
                if "tool_name" in reply and reply.get("tool_name") != step.tool_name:
                    problems.append(
                        f"第 {position} 条：截断工具名 {reply.get('tool_name')!r} 往返后变成 {step.tool_name!r}"
                    )
                if "arguments_raw" in reply and reply.get("arguments_raw") != step.arguments_raw:
                    problems.append(
                        f"第 {position} 条：截断参数 {reply.get('arguments_raw')!r} 往返后变成 {step.arguments_raw!r}"
                    )
            continue
        if fault is not None:
            problems.append(f"第 {position} 条：故障 {fault!r} 往返后变成了正常回复")
            continue

        choice = (reply.get("choices") or [{}])[0]
        message = choice.get("message", {})
        expected_text = message.get("content") or ""
        if step.text != expected_text:
            problems.append(f"第 {position} 条：文本 {expected_text!r} 往返后变成 {step.text!r}")

        expected_reasoning = message.get("reasoning_content") or ""
        if step.reasoning != expected_reasoning:
            problems.append(
                f"第 {position} 条：推理文本 {expected_reasoning!r} 往返后变成 {step.reasoning!r}"
            )

        expected_finish = choice.get("finish_reason")
        actual_finish = step.resolved_finish_reason()
        if expected_finish is not None and actual_finish != expected_finish:
            problems.append(
                f"第 {position} 条：finish_reason {expected_finish!r} 往返后变成 {actual_finish!r}"
            )

        expected_calls = message.get("tool_calls") or []
        if len(step.tool_calls) != len(expected_calls):
            problems.append(
                f"第 {position} 条：工具调用 {len(expected_calls)} 个往返后变成 {len(step.tool_calls)} 个"
            )
            continue
        for call_index, (expected, actual) in enumerate(zip(expected_calls, step.tool_calls), 1):
            expected_id = expected.get("id")
            actual_id = actual.get("id")
            if expected_id is not None and expected_id != actual_id:
                problems.append(
                    f"第 {position} 条第 {call_index} 个调用："
                    + f"id {expected_id!r} 往返后变成 {actual_id!r}"
                )
            expected_fn = expected.get("function", {})
            actual_fn = actual.get("function", {})
            if expected_fn.get("name") != actual_fn.get("name"):
                problems.append(
                    f"第 {position} 条第 {call_index} 个调用："
                    + f"工具名 {expected_fn.get('name')!r} 往返后变成 {actual_fn.get('name')!r}"
                )
            if expected_fn.get("arguments") != actual_fn.get("arguments"):
                problems.append(
                    f"第 {position} 条第 {call_index} 个调用："
                    + f"参数 {expected_fn.get('arguments')!r} 往返后变成 {actual_fn.get('arguments')!r}"
                )
    return problems
