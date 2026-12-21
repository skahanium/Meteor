"""M0 临时演示脚本：模拟三轮对话，产生一份增长的抓包，用来验证 X 光片。

> 生命周期：M1 跑通最小循环并用真实 meteor 抓包替换原理 02 数据后删除。它**不是 harness**，只为验证 X 光工具而存在。

它模拟的循环是：发请求 → 模型要调工具 → 执行工具 → 把结果贴回对话 → 再发。
真实 harness（M1）要做的事比这多得多：权限、截断、重试、压缩、中断……
这里只保留最核心的一步——**对话在增长**。

运行::

    pdm run python notes/m0_demo.py

输出抓包文件和 X 光片。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx

# 让 notes/ 下的脚本能导入 src/ 里的包
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from meteor.testing.capture import render  # noqa: E402
from meteor.testing.fake_model import FakeModel  # noqa: E402
from meteor.testing.script import parse_replies  # noqa: E402

#: 演示用的工作区：一个真实的小目录，让工具输出是真实的。
WORK = Path("/tmp/meteor-m0-demo")
OUT = Path("/tmp/meteor-m0-demo-captures.jsonl")

#: 剧本：两轮工具调用，第三轮回答。
SCRIPT = [
    {"tool_calls": [{"id": "c1", "name": "bash", "arguments": {"command": "ls -1"}}]},
    {"tool_calls": [{"id": "c2", "name": "bash", "arguments": {"command": "head -3 notes.md"}}]},
    {"text": "目录里只有 notes.md，一共 3 行：牛奶、鸡蛋、咖啡豆。"},
]

#: 工具说明书。真实 harness 里这是要花 token 的（X 光片会显示它占多少）。
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": "运行一条 shell 命令，返回 stdout 与 stderr",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
            },
        },
    }
]

SYSTEM = "You are a coding agent. Use the bash tool to inspect files."


def run_bash(command: str) -> str:
    """真的执行命令——工具输出是真实内容，X 光片才有意义。"""
    # 用 bash -c 而不是 -lc（login shell）：本机的 login shell 会往 stderr 写一段
    # [ShellDetectionFailure] 警告，混进工具输出里把演示结果弄脏。
    # 真实 harness 要不要用 -lc 是另一个问题（它会加载用户的 profile）。
    result = subprocess.run(
        ["bash", "-c", command], cwd=WORK, capture_output=True, text=True, timeout=10
    )
    return result.stdout + result.stderr


def main() -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    (WORK / "notes.md").write_text("牛奶\n鸡蛋\n咖啡豆\n", encoding="utf-8")

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": "看看目录里有什么，再读一下 notes.md。"},
    ]

    with FakeModel(parse_replies(SCRIPT)) as fake, httpx.Client(trust_env=False, timeout=10) as client:
        for turn in range(len(SCRIPT)):
            response = client.post(
                f"{fake.base_url}/chat/completions",
                json={"model": "fake", "messages": messages, "tools": TOOLS},
            )
            message = response.json()["choices"][0]["message"]
            messages.append(message)          # 模型的回复进对话
            print(f"第 {turn + 1} 轮：", end="")

            if not message.get("tool_calls"):
                print(f"模型回答：{message['content']}")
                break

            # 模型要调工具：执行，把结果贴回对话
            for call in message["tool_calls"]:
                command = call["function"]["arguments"]
                import json

                output = run_bash(json.loads(command)["command"])
                print(f"调 {call['function']['name']}({command}) → {output.strip()[:40]!r}")
                messages.append(
                    {"role": "tool", "tool_call_id": call["id"], "content": output}
                )

        fake.write_captures(OUT)

    print(f"\n抓包已写入 {OUT}\n")
    print(render(__import__("meteor.testing.capture", fromlist=["load_captures"]).load_captures(OUT)))


if __name__ == "__main__":
    main()
