"""DeepSeek 真实模型端到端冒烟测试（默认跳过，设置 DEEPSEEK_API_KEY 后运行）。

运行方式::

    DEEPSEEK_API_KEY=sk-... pdm run pytest -v tests/test_deepseek_smoke.py
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.model import ChatCompletionsProvider
from meteor.tools import create_builtin_registry
from meteor.types import AgentSpec, Boundary, Budget, ToolResultEvent

API_KEY = os.environ.get("DEEPSEEK_API_KEY", "").strip()
BASE_URL = os.environ.get("METEOR_BASE_URL", "https://api.deepseek.com/v1").strip()

pytestmark = pytest.mark.skipif(
    not API_KEY,
    reason="需要设置 DEEPSEEK_API_KEY 才会运行真实 DeepSeek 冒烟测试",
)


@pytest.mark.parametrize("model_name", ["deepseek-chat", "deepseek-reasoner"])
async def test_deepseek_read_file_and_bash_end_to_end(
    tmp_path: Path, model_name: str
) -> None:
    (tmp_path / "secret_note.txt").write_text("METEOR_SMOKE_42\n", encoding="utf-8")

    async with ChatCompletionsProvider(
        base_url=BASE_URL,
        api_key=API_KEY,
        default_model=model_name,
        timeout=90.0,
    ) as provider:
        agent = AgentHandle(
            id=f"smoke-{model_name}",
            spec=AgentSpec(
                name="smoke",
                model=model_name,
                boundary=Boundary(workspace=tmp_path),
                budget=Budget(max_steps=8),
            ),
            model=provider,
            tools=create_builtin_registry(),
        )
        agent.add_user_message(
            "请先查看当前工作区里的文件名，然后用 read_file 读取 secret_note.txt，最后只回复文件里的那一行文本。"
        )
        result = await run_agent(agent)

    assert result.cancelled is False
    assert "METEOR_SMOKE_42" in result.text
    assert result.usage.prompt_tokens > 0
    tool_events = [e for e in agent.log.events_for(agent.id) if isinstance(e, ToolResultEvent)]
    assert any(e.name == "read_file" and not e.result.is_error for e in tool_events)
