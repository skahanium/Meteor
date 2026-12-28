"""M7-5 委派工具与三段回传格式（``delegate(spec, task)``）。

验收点（step-05 施工单）：

* 真实 ``run_agent`` 里模型调 ``delegate``、子智能体跑完、父拿到三段回传；
* 子智能体的完整上下文**不进**父上下文（抓包确认：父的请求里没有子的中间消息）；
* 委派**不能**放宽边界：子 spec 要更宽的边界时拒绝（接 M7-4 的收窄器）；
* 说明书顺序稳定（``delegate`` 追加在内置原语之后，不抖动前缀）；
* 深度上限生效（``max_depth``）；并行委派两个子智能体互不污染；
* 恢复 / 分叉回归；``loop.py`` 未动（< 291）；零回归；``basedpyright`` 0/0。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from meteor.agent import AgentHandle, run_agent
from meteor.agent.delegate import (
    DELEGATE_DESCRIPTION,
    DELEGATE_SCHEMA,
    MAX_EVIDENCE_ITEMS,
    collect_changes,
    collect_evidence,
    format_return,
    make_delegate_tool,
)
from meteor.permission import PermissionEngine
from meteor.testing.script import parse_replies
from meteor.testing.scripted import ScriptedProvider
from meteor.testing.tree_harness import build_agent
from meteor.tools import create_builtin_registry
from meteor.context.recovery import validate_log
from meteor.types import (
    AgentFinishedEvent,
    AgentSpawnedEvent,
    HarnessMessageEvent,
    Boundary,
    SideEffectEvent,
    ToolResultBlock,
    ToolResultEvent,
)


def _delegate_call(task: str, name: str = "researcher", **spec_extra: Any) -> dict[str, Any]:
    return {
        "tool_calls": [
            {
                "id": "c-delegate",
                "name": "delegate",
                "arguments": {"spec": {"name": name, **spec_extra}, "task": task},
            }
        ]
    }


def _tools() -> Any:
    return create_builtin_registry(extra_tools=(make_delegate_tool(),))


def _root(
    provider: Any,
    workspace: Path,
    *,
    max_steps: int = 10,
    max_depth: int = 3,
    mode: Any = "workspace-write",
) -> AgentHandle:
    root = build_agent(
        provider,
        agent_id="root",
        workspace=workspace,
        max_steps=max_steps,
        max_depth=max_depth,
        tools=_tools(),
    )
    from dataclasses import replace

    root.spec = replace(
        root.spec,
        boundary=Boundary(workspace=workspace, mode=mode),
    )
    root.engine = PermissionEngine(boundary=root.spec.boundary)
    return root


def _captured_messages(provider: ScriptedProvider, agent_id: str) -> list[str]:
    """该 agent 收到的每次请求里全部消息的可见文本（含工具结果，抓包断言用）。"""
    out: list[str] = []
    for item in provider.requests.get(agent_id, []):
        for message in item.request.messages:
            out.append(message.text)
            for block in message.tool_results:
                out.append(block.content)
    return out


# --------------------------------------------------------------------------- #
# 回传格式（纯函数）
# --------------------------------------------------------------------------- #


class TestReturnFormat:
    def test_three_sections_always_present_even_when_empty(self) -> None:
        text = format_return("", (), ())
        assert "result:" in text
        assert "evidence:" in text
        assert "changes:" in text
        assert "（子智能体没有返回文本）" in text
        assert "（无）" in text
        assert "（无改动）" in text

    def test_three_sections_with_content(self) -> None:
        text = format_return("完成了", ("read_file a.py（行 1-2 / 共 2 行）",), ("out.txt",))
        assert text.index("result:") < text.index("evidence:") < text.index("changes:")
        assert "完成了" in text
        assert "- read_file a.py（行 1-2 / 共 2 行）" in text
        assert "- out.txt" in text

    def test_evidence_collects_successful_reads_and_commands(self, tmp_path: Path) -> None:
        path = tmp_path / "a.py"
        events = (
            ToolResultEvent(
                agent_id="child",
                parent_id="root",
                name="read_file",
                result=ToolResultBlock(
                    tool_call_id="c1",
                    content="...",
                    metadata={"path": path, "start_line": 1, "end_line": 2, "total_lines": 2},
                ),
            ),
            ToolResultEvent(
                agent_id="child",
                parent_id="root",
                name="bash",
                result=ToolResultBlock(
                    tool_call_id="c2",
                    content="ok",
                    metadata={"command": "pytest -q", "exit_code": 0, "timed_out": False},
                ),
            ),
            ToolResultEvent(
                agent_id="child",
                parent_id="root",
                name="read_file",
                result=ToolResultBlock(tool_call_id="c3", content="失败", is_error=True),
            ),
            ToolResultEvent(
                agent_id="child",
                parent_id="root",
                name="bash",
                result=ToolResultBlock(
                    tool_call_id="c4",
                    content="[退出码：1]",
                    is_error=True,
                    metadata={"command": "pytest -q tests/test_x.py", "exit_code": 1, "timed_out": False},
                ),
            ),
            ToolResultEvent(
                agent_id="child",
                parent_id="root",
                name="bash",
                result=ToolResultBlock(
                    tool_call_id="c5",
                    content="超时",
                    is_error=True,
                    metadata={"command": "sleep 10", "exit_code": None, "timed_out": True},
                ),
            ),
        )
        evidence = collect_evidence(events, workspace=tmp_path)
        assert evidence == (
            "read_file a.py（行 1-2 / 共 2 行）",
            "bash `pytest -q`（退出码 0）",
            "bash `pytest -q tests/test_x.py`（退出码 1）",
            "bash `sleep 10`（超时）",
        ), "实际执行过的 bash 命令（非零退出码 / 超时）也是可核对的依据"

    def test_evidence_is_deduplicated_and_bounded(self, tmp_path: Path) -> None:
        events = []
        for index in range(MAX_EVIDENCE_ITEMS + 3):
            events.append(
                ToolResultEvent(
                    agent_id="child",
                    name="bash",
                    result=ToolResultBlock(
                        tool_call_id=f"c{index}",
                        content="ok",
                        metadata={"command": f"echo {index}", "exit_code": 0},
                    ),
                )
            )
        evidence = collect_evidence(tuple(events), workspace=tmp_path)
        assert len(evidence) == MAX_EVIDENCE_ITEMS + 1
        assert evidence[-1] == "（另有 3 条依据未列出）"
        repeated = (
            ToolResultEvent(
                agent_id="child",
                name="bash",
                result=ToolResultBlock(
                    tool_call_id="r1",
                    content="ok",
                    metadata={"command": "ls", "exit_code": 0},
                ),
            ),
            ToolResultEvent(
                agent_id="child",
                name="bash",
                result=ToolResultBlock(
                    tool_call_id="r2",
                    content="ok",
                    metadata={"command": "ls", "exit_code": 0},
                ),
            ),
        )
        assert collect_evidence(repeated, workspace=tmp_path) == ("bash `ls`（退出码 0）",)

    def test_changes_list_file_writes_only_and_relative_to_workspace(self, tmp_path: Path) -> None:
        inside = tmp_path / "out.txt"
        outside = tmp_path.parent / "elsewhere.txt"
        events = (
            SideEffectEvent(
                agent_id="child",
                parent_id="root",
                tool_call_id="c1",
                tool_name="write_file",
                kind="file_write",
                target=str(inside),
            ),
            SideEffectEvent(
                agent_id="child",
                parent_id="root",
                tool_call_id="c2",
                tool_name="edit_file",
                kind="file_edit",
                target=str(inside),
            ),
            SideEffectEvent(
                agent_id="child",
                parent_id="root",
                tool_call_id="c3",
                tool_name="bash",
                kind="process_spawn",
                target="pytest",
            ),
            SideEffectEvent(
                agent_id="child",
                parent_id="root",
                tool_call_id="c4",
                tool_name="write_file",
                kind="file_write",
                target=str(outside),
            ),
        )
        changes = collect_changes(events, workspace=tmp_path)
        assert changes == ("out.txt", str(outside.resolve()))


# --------------------------------------------------------------------------- #
# 工具说明书 / 注册表顺序
# --------------------------------------------------------------------------- #


class TestDescriptionAndRegistry:
    def test_description_discourages_misuse(self) -> None:
        assert "什么时候不该用" in DELEGATE_DESCRIPTION
        assert "短任务" in DELEGATE_DESCRIPTION
        assert "直接做" in DELEGATE_DESCRIPTION
        assert "关键依据" in DELEGATE_DESCRIPTION and "改动清单" in DELEGATE_DESCRIPTION

    def test_schema_requires_spec_and_task(self) -> None:
        assert DELEGATE_SCHEMA["required"] == ["spec", "task"]
        assert DELEGATE_SCHEMA["additionalProperties"] is False
        spec = DELEGATE_SCHEMA["properties"]["spec"]
        assert spec["required"] == ["name"]
        assert spec["additionalProperties"] is False

    def test_delegate_is_appended_after_builtins_in_stable_order(self) -> None:
        names = _tools().names()
        assert names == (
            "read_file",
            "write_file",
            "edit_file",
            "bash",
            "mark_context",
            "sweep_context",
            "delegate",
        )
        assert names == _tools().names(), "顺序必须稳定——说明书抖动会打掉前缀缓存"

    def test_default_registry_does_not_register_delegate(self) -> None:
        """``tools/`` 不依赖 ``agent/``：``delegate`` 只在 ``app/`` 装配时追加。"""
        assert "delegate" not in create_builtin_registry().names()

    def test_delegate_is_a_normal_pipeline_tool(self) -> None:
        tool = make_delegate_tool()
        assert tool.name == "delegate"
        assert tool.access is not None and tool.access.action == "read"


# --------------------------------------------------------------------------- #
# 真实 run_agent 端到端
# --------------------------------------------------------------------------- #


class TestDelegateEndToEnd:
    async def test_parent_delegates_and_receives_three_part_return(self, tmp_path: Path) -> None:
        (tmp_path / "a.py").write_text("CHILD_ONLY_CONTENT_12345 = 42\n", encoding="utf-8")
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call("读 a.py 并总结"),
                        {"text": "父完成：已收到子智能体结论。"},
                    ]
                ),
                "researcher": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-read",
                                    "name": "read_file",
                                    "arguments": {"path": "a.py"},
                                }
                            ]
                        },
                        {"text": "a.py 里写着 42。"},
                    ]
                ),
            }
        )
        root = _root(provider, tmp_path)
        root.add_user_message("父任务：查一下 a.py")

        result = await run_agent(root, turn_id="t-root")

        assert result.text == "父完成：已收到子智能体结论。"
        assert result.steps == 2
        # 父拿到三段回传
        tool_results = [
            e for e in root.log.events_for("root") if isinstance(e, ToolResultEvent)
        ]
        assert len(tool_results) == 1
        block = tool_results[0].result
        assert not block.is_error
        assert "result:" in block.content and "evidence:" in block.content
        assert "changes:" in block.content
        assert "a.py 里写着 42。" in block.content
        assert "read_file a.py" in block.content
        assert "- （无改动）" in block.content
        assert block.metadata is not None
        assert block.metadata["result"] == "a.py 里写着 42。"
        assert block.metadata["evidence"] == ("read_file a.py（行 1-1 / 共 1 行）",)
        assert block.metadata["changes"] == ()

        # 子智能体确实派生并跑完；日志血缘合法
        spawned = [e for e in root.log.all_events() if isinstance(e, AgentSpawnedEvent)]
        assert len(spawned) == 1 and spawned[0].child_id == "researcher"
        finished = [e for e in root.log.all_events() if isinstance(e, AgentFinishedEvent)]
        assert any(e.agent_id == "researcher" and e.reason == "completed" for e in finished)
        assert validate_log(root.log.all_events()) == []
        assert root.children == []

        # 抓包：子的完整上下文不进父上下文（父只看到回传，没看到子读到的内容）
        root_messages = _captured_messages(provider, "root")
        assert "CHILD_ONLY_CONTENT_12345" not in "\n".join(root_messages), (
            "子智能体读到的中间内容不能进父的请求"
        )
        assert any("a.py 里写着 42。" in text for text in root_messages), "回传本身应进父上下文"

        # 反过来：父的消息也不在子的上下文里
        child_messages = _captured_messages(provider, "researcher")
        assert not any("父任务：查一下 a.py" in text for text in child_messages)

    async def test_child_changes_are_listed_in_return(self, tmp_path: Path) -> None:
        (tmp_path / "a.py").write_text("x = 1\n", encoding="utf-8")
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [_delegate_call("把结果写到私有目录", boundary={"mode": "workspace-write"}), {"text": "父完成"}]
                ),
                "researcher": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-write",
                                    "name": "write_file",
                                    "arguments": {
                                        "path": ".meteor/agents/researcher/out.txt",
                                        "content": "v = 42\n",
                                    },
                                }
                            ]
                        },
                        {"text": "已写入私有目录的 out.txt。"},
                    ]
                ),
            }
        )
        root = _root(provider, tmp_path)
        root.add_user_message("写个文件")

        await run_agent(root, turn_id="t-root")

        block = next(
            e.result
            for e in root.log.events_for("root")
            if isinstance(e, ToolResultEvent)
        )
        assert not block.is_error
        assert block.metadata is not None
        assert block.metadata["changes"] == (".meteor/agents/researcher/out.txt",)
        assert "- .meteor/agents/researcher/out.txt" in block.content
        assert not (tmp_path / "out.txt").exists(), "子智能体不能直接改主工作区"
        assert (
            tmp_path / ".meteor/agents/researcher/out.txt"
        ).read_text(encoding="utf-8") == "v = 42\n"

    async def test_child_return_is_delivered_to_parent_inbox_without_duplicate_message(
        self, tmp_path: Path
    ) -> None:
        """子返回进父 inbox；已有 delegate 工具结果时不重复插 HarnessMessageEvent。"""
        provider = ScriptedProvider(
            {
                "root": parse_replies([_delegate_call("子任务"), {"text": "父完成"}]),
                "researcher": parse_replies([{"text": "子结论"}]),
            }
        )
        root = _root(provider, tmp_path)
        root.add_user_message("父任务")

        await run_agent(root, turn_id="t-root")

        assert not root.inbox, "子返回应已被收件箱消费"
        harness = [
            e
            for e in root.log.events_for("root")
            if isinstance(e, HarnessMessageEvent) and "子智能体" in e.message.text
        ]
        assert harness == [], "同一份返回已作为 delegate 工具结果进入父上下文，不应重复插入"


# --------------------------------------------------------------------------- #
# 边界永不放宽 / 默认最窄 / 深度上限
# --------------------------------------------------------------------------- #


class TestBoundaryAndDepth:
    async def test_wider_mode_is_rejected(self, tmp_path: Path) -> None:
        provider = ScriptedProvider({"root": parse_replies([{"text": "不会走到"}])})
        root = _root(provider, tmp_path, mode="read-only")
        root.add_user_message("派个更宽的子智能体")
        script = parse_replies(
            [
                _delegate_call("任务", boundary={"mode": "workspace-write"}),
                {"text": "父收到拒绝"},
            ]
        )
        provider = ScriptedProvider({"root": script})
        root.model = provider

        result = await run_agent(root, turn_id="t-root")

        assert result.text == "父收到拒绝"
        block = next(
            e.result for e in root.log.events_for("root") if isinstance(e, ToolResultEvent)
        )
        assert block.is_error
        assert "委派被拒绝" in block.content
        assert "档位" in block.content or "更宽" in block.content
        assert not [e for e in root.log.all_events() if isinstance(e, AgentSpawnedEvent)]
        assert root.children == []

    async def test_wider_workspace_is_rejected(self, tmp_path: Path) -> None:
        sub = tmp_path / "sub"
        sub.mkdir()
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call("任务", boundary={"workspace": str(tmp_path)}),
                        {"text": "父收到拒绝"},
                    ]
                )
            }
        )
        root = _root(provider, sub)
        root.add_user_message("派个更宽工作区的子智能体")

        result = await run_agent(root, turn_id="t-root")

        assert result.text == "父收到拒绝"
        block = next(
            e.result for e in root.log.events_for("root") if isinstance(e, ToolResultEvent)
        )
        assert block.is_error
        assert "委派被拒绝" in block.content
        assert "工作区" in block.content
        assert root.children == []

    async def test_wider_hosts_are_rejected(self, tmp_path: Path) -> None:
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call(
                            "任务", boundary={"allowed_hosts": ["a.example", "b.example"]}
                        ),
                        {"text": "父收到拒绝"},
                    ]
                )
            }
        )
        root = _root(provider, tmp_path)
        from dataclasses import replace

        root.spec = replace(
            root.spec,
            boundary=Boundary(workspace=tmp_path, allowed_hosts=("a.example",)),
        )
        root.engine = PermissionEngine(boundary=root.spec.boundary)
        root.add_user_message("派子智能体")

        result = await run_agent(root, turn_id="t-root")

        assert result.text == "父收到拒绝"
        block = next(
            e.result for e in root.log.events_for("root") if isinstance(e, ToolResultEvent)
        )
        assert block.is_error and "主机" in block.content
        assert root.children == []

    async def test_default_child_boundary_is_write_isolated(self, tmp_path: Path) -> None:
        """不显式给边界时子智能体默认写隔离：读父工作区、只写私有目录——写主工作区被拒绝。"""
        provider = ScriptedProvider(
            {
                "root": parse_replies([_delegate_call("试着写个文件"), {"text": "父完成"}]),
                "researcher": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-write",
                                    "name": "write_file",
                                    "arguments": {"path": "nope.txt", "content": "x"},
                                }
                            ]
                        },
                        {"text": "写不了，主工作区不可写（写隔离）。"},
                    ]
                ),
            }
        )
        root = _root(provider, tmp_path)
        root.add_user_message("派子智能体")

        await run_agent(root, turn_id="t-root")

        assert not (tmp_path / "nope.txt").exists(), "默认写隔离的子智能体不能写主工作区"
        block = next(
            e.result for e in root.log.events_for("root") if isinstance(e, ToolResultEvent)
        )
        assert block.metadata is not None
        assert block.metadata["changes"] == ()
        assert "- （无改动）" in block.content
        assert (tmp_path / ".meteor/agents/researcher").is_dir(), "私有目录应已创建"

    async def test_depth_limit_is_enforced_by_delegate(self, tmp_path: Path) -> None:
        provider = ScriptedProvider(
            {
                "root": parse_replies([_delegate_call("任务"), {"text": "父完成"}])
            }
        )
        root = _root(provider, tmp_path, max_depth=0)
        root.add_user_message("派子智能体")

        result = await run_agent(root, turn_id="t-root")

        assert result.text == "父完成"
        block = next(
            e.result for e in root.log.events_for("root") if isinstance(e, ToolResultEvent)
        )
        assert block.is_error
        assert "委派被拒绝" in block.content
        assert "深度上限" in block.content
        assert not [e for e in root.log.all_events() if isinstance(e, AgentSpawnedEvent)]


# --------------------------------------------------------------------------- #
# 并行委派：两个子智能体互不污染
# --------------------------------------------------------------------------- #


class TestNestedDelegation:
    async def test_grandchild_changes_surface_in_parent_return(self, tmp_path: Path) -> None:
        """嵌套委派：孙子的改动与依据汇总进子对父的回传（改动清单不丢层）。"""
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        _delegate_call(
                            "让子智能体改文件", boundary={"mode": "workspace-write"}
                        ),
                        {"text": "父完成"},
                    ]
                ),
                "researcher": parse_replies(
                    [
                        _delegate_call(
                            "写 mid.txt",
                            name="writer",
                            boundary={"mode": "workspace-write"},
                        ),
                        {"text": "子任务完成"},
                    ]
                ),
                "writer": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-write",
                                    "name": "write_file",
                                    "arguments": {
                                        "path": ".meteor/agents/writer/mid.txt",
                                        "content": "mid\n",
                                    },
                                }
                            ]
                        },
                        {"text": "写完了"},
                    ]
                ),
            }
        )
        root = _root(provider, tmp_path)
        root.add_user_message("父任务")

        await run_agent(root, turn_id="t-root")

        block = next(
            e.result for e in root.log.events_for("root") if isinstance(e, ToolResultEvent)
        )
        assert not block.is_error
        assert block.metadata is not None
        assert block.metadata["changes"] == (".meteor/agents/writer/mid.txt",)
        assert "- .meteor/agents/writer/mid.txt" in block.content


class TestParallelDelegation:
    async def test_two_parallel_delegations_do_not_pollute_each_other(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "a.txt").write_text("MARKER_A_CONTENT\n", encoding="utf-8")
        (tmp_path / "b.txt").write_text("MARKER_B_CONTENT\n", encoding="utf-8")
        parent_step = {
            "tool_calls": [
                {
                    "id": "c-a",
                    "name": "delegate",
                    "arguments": {"spec": {"name": "worker-a"}, "task": "读 a.txt"},
                },
                {
                    "id": "c-b",
                    "name": "delegate",
                    "arguments": {"spec": {"name": "worker-b"}, "task": "读 b.txt"},
                },
            ]
        }
        provider = ScriptedProvider(
            {
                "root": parse_replies([parent_step, {"text": "两个子智能体都完成。"}]),
                "worker-a": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "a-read",
                                    "name": "read_file",
                                    "arguments": {"path": "a.txt"},
                                }
                            ]
                        },
                        {"text": "A 的结论"},
                    ]
                ),
                "worker-b": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "b-read",
                                    "name": "read_file",
                                    "arguments": {"path": "b.txt"},
                                }
                            ]
                        },
                        {"text": "B 的结论"},
                    ]
                ),
            }
        )
        root = _root(provider, tmp_path)
        root.add_user_message("并行查两个文件")

        result = await run_agent(root, turn_id="t-root")

        assert result.text == "两个子智能体都完成。"
        assert result.finish_reason == "stop"
        blocks = [
            e.result for e in root.log.events_for("root") if isinstance(e, ToolResultEvent)
        ]
        assert [b.tool_call_id for b in blocks] == ["c-a", "c-b"]
        assert "A 的结论" in blocks[0].content and "MARKER_A_CONTENT" not in blocks[0].content
        assert "B 的结论" in blocks[1].content and "MARKER_B_CONTENT" not in blocks[1].content
        assert "read_file a.txt" in blocks[0].content
        assert "read_file b.txt" in blocks[1].content
        assert validate_log(root.log.all_events()) == []
        spawned = {
            e.child_id for e in root.log.all_events() if isinstance(e, AgentSpawnedEvent)
        }
        assert spawned == {"worker-a", "worker-b"}
        # 子之间互不污染：A 的请求里没有 B 的内容，反之亦然
        a_messages = "\n".join(_captured_messages(provider, "worker-a"))
        b_messages = "\n".join(_captured_messages(provider, "worker-b"))
        assert "MARKER_B_CONTENT" not in a_messages
        assert "MARKER_A_CONTENT" not in b_messages
        # 父的第二次请求里也没有任何子智能体的中间内容
        root_requests = provider.requests.get("root", [])
        assert len(root_requests) == 2
        final_messages = "\n".join(m.text for m in root_requests[-1].request.messages)
        assert "MARKER_A_CONTENT" not in final_messages
        assert "MARKER_B_CONTENT" not in final_messages


# --------------------------------------------------------------------------- #
# 错误路径 / 恢复分叉回归 / 守卫
# --------------------------------------------------------------------------- #


class TestErrorPaths:
    async def test_child_model_failure_returns_error_but_parent_continues(
        self, tmp_path: Path
    ) -> None:
        provider = ScriptedProvider(
            {"root": parse_replies([_delegate_call("任务"), {"text": "父继续完成"}])}
        )
        root = _root(provider, tmp_path)
        root.add_user_message("派子智能体")

        result = await run_agent(root, turn_id="t-root")

        assert result.text == "父继续完成"
        block = next(
            e.result for e in root.log.events_for("root") if isinstance(e, ToolResultEvent)
        )
        assert block.is_error
        assert "委派失败" in block.content
        assert "result:" in block.content and "evidence:" in block.content
        assert "changes:" in block.content
        finished = [
            e
            for e in root.log.all_events()
            if isinstance(e, AgentFinishedEvent) and e.agent_id == "researcher"
        ]
        assert any(e.reason == "error" for e in finished)
        assert validate_log(root.log.all_events()) == []

    async def test_missing_task_is_rejected_by_schema(self, tmp_path: Path) -> None:
        provider = ScriptedProvider(
            {
                "root": parse_replies(
                    [
                        {
                            "tool_calls": [
                                {
                                    "id": "c-bad",
                                    "name": "delegate",
                                    "arguments": {"spec": {"name": "x"}},
                                }
                            ]
                        },
                        {"text": "父完成"},
                    ]
                )
            }
        )
        root = _root(provider, tmp_path)
        root.add_user_message("调用缺 task")

        await run_agent(root, turn_id="t-root")

        block = next(
            e.result for e in root.log.events_for("root") if isinstance(e, ToolResultEvent)
        )
        assert block.is_error and "参数校验失败" in block.content
        assert not [e for e in root.log.all_events() if isinstance(e, AgentSpawnedEvent)]


class TestCancelAndModelStack:
    async def test_parent_cancel_stops_running_child_and_reaps_it(
        self, tmp_path: Path
    ) -> None:
        """父在子智能体运行期间取消：子停、父收尾为 cancelled、日志无悬空 id。"""
        from collections.abc import AsyncIterator
        from typing import Any as _Any

        inner = ScriptedProvider(
            {
                "root": parse_replies([_delegate_call("子任务"), {"text": "不会走到"}]),
                "researcher": parse_replies([{"text": "子答"}],),
            }
        )
        parent_ref: dict[str, AgentHandle] = {}

        class _CancelParentWhenChildRuns:
            async def stream(self, request: _Any, cancel: _Any) -> AsyncIterator[_Any]:
                if request.cache_key == "researcher" and "root" in parent_ref:
                    parent_ref["root"].cancel.cancel("用户按下 Ctrl-C")
                async for event in inner.stream(request, cancel):
                    yield event

        root = _root(inner, tmp_path)
        root.model = _CancelParentWhenChildRuns()  # type: ignore[assignment]
        parent_ref["root"] = root
        root.add_user_message("父任务")

        result = await run_agent(root, turn_id="t-root")

        assert result.cancelled
        assert result.finish_reason == "cancelled"
        assert root.children == [], "父取消要回收子智能体"
        finished = [
            e
            for e in root.log.all_events()
            if isinstance(e, AgentFinishedEvent) and e.agent_id == "researcher"
        ]
        assert finished and finished[0].reason == "cancelled"
        assert not root.inbox, "取消路径不应把子返回排进父 inbox"
        assert validate_log(root.log.all_events()) == [], "不得留下悬空 tool_call_id"

    async def test_delegate_child_gets_model_stack_view_for_its_own_events(
        self, tmp_path: Path
    ) -> None:
        """模型栈（带 ``with_agent``）给子智能体一份独立事件绑定的视图。

        子智能体的 ``ModelAttemptEvent`` 必须记到子智能体自己的 ``agent_id`` 上
        （``ModelStack.with_agent`` 按子 recorder 重建重试包装链，而不是共享父的回调）；
        父的 recorder 不被改写。
        """
        from meteor.app.model_wiring import (
            ModelEventRecorder,
            ModelStack,
            with_model_label,
        )
        from meteor.model.base import ModelConnectionError
        from meteor.model.retry import RetryAttempt, RetryingProvider, RetryPolicy
        from meteor.types import ModelAttemptEvent

        inner = ScriptedProvider(
            {
                "root": parse_replies([_delegate_call("子任务"), {"text": "父完成"}]),
                "researcher": parse_replies([{"text": "子结论"}]),
            }
        )
        attempts_seen: list[str] = []

        from collections.abc import AsyncIterator

        from meteor.types import ModelStreamEvent

        class _FlakyFirstCall:
            """子智能体的第一次请求失败一次（零事件），第二次成功；父的请求正常。"""

            def __init__(self) -> None:
                self._failed: set[str] = set()

            async def stream(
                self, request: Any, cancel: Any
            ) -> AsyncIterator[ModelStreamEvent]:
                if request.cache_key == "researcher" and "researcher" not in self._failed:
                    self._failed.add("researcher")
                    raise ModelConnectionError("临时失败")
                async for event in inner.stream(request, cancel):
                    yield event

        def make_provider(rec: ModelEventRecorder) -> Any:
            def on_attempt(attempt: RetryAttempt) -> None:
                attempts_seen.append(f"{rec.agent.id if rec.agent else 'unbound'}:{attempt.error_kind}")
                with_model_label(rec, "deepseek-chat")(attempt)

            return RetryingProvider(
                _FlakyFirstCall(),
                RetryPolicy(max_attempts=2, base_delay=0.0, jitter=0.0),
                on_attempt=on_attempt,
            )

        base_recorder = ModelEventRecorder()
        stack = ModelStack(
            provider=make_provider(base_recorder),
            recorder=base_recorder,
            owners=(),
            _provider_factory=make_provider,
        )
        root = _root(inner, tmp_path)
        root.model = stack
        stack.bind_agent(root)

        root.add_user_message("父任务")
        result = await run_agent(root, turn_id="t-root")

        assert result.text == "父完成"
        assert stack.recorder.agent is root, "父的 recorder 仍绑在根句柄上"
        root_attempts = [
            e
            for e in root.log.all_events()
            if isinstance(e, ModelAttemptEvent) and e.agent_id == "root"
        ]
        assert root_attempts and all(e.parent_id is None for e in root_attempts)
        child_attempts = [
            e
            for e in root.log.all_events()
            if isinstance(e, ModelAttemptEvent) and e.agent_id == "researcher"
        ]
        assert child_attempts, "子智能体的重试事件应记到子智能体日志上（agent_id=researcher）"
        assert all(e.parent_id == "root" for e in child_attempts)
        assert any(e.error_kind == "ModelConnectionError" for e in child_attempts)
        assert any(e.error_kind == "" for e in child_attempts)
        assert validate_log(root.log.all_events()) == []

    async def test_build_model_stack_with_agent_rebinds_wrappers(self, tmp_path: Path) -> None:
        """``build_model_stack`` 构造的栈：``with_agent`` 给出绑定子 recorder 的新包装链。"""
        from meteor.app.model_wiring import build_model_stack
        from meteor.config import Config
        from meteor.model.fallback import FallbackProvider
        from meteor.model.retry import RetryingProvider

        stack = build_model_stack(
            Config(
                model="m",
                base_url="http://127.0.0.1:1/v1",
                retry_max_attempts=2,
                fallback_models=("backup",),
            )
        )
        agent = build_agent(ScriptedProvider({}), agent_id="child", parent_id="root", workspace=tmp_path)
        view = stack.with_agent(agent)

        assert view.recorder.agent is agent
        assert view.recorder is not stack.recorder
        assert view.provider is not stack.provider
        assert isinstance(view.provider, FallbackProvider)
        assert isinstance(stack.provider, FallbackProvider)
        assert view.provider.primary is not stack.provider.primary
        assert isinstance(view.provider.primary, RetryingProvider)
        assert view.provider.on_degraded == view.recorder.on_degraded
        assert view.provider.on_degraded != stack.provider.on_degraded
        # 共享底层客户端：owners 仍由原栈统一关闭，视图不持有
        assert view.owners == ()
        await stack.aclose()


class TestRecoveryAndForkRegression:
    async def test_session_with_delegate_events_restores_and_forks(self, tmp_path: Path) -> None:
        from meteor.agent import fork_agent, restore_agent
        from meteor.app.session_wiring import start_new_session
        from meteor.context import ForkPoint
        from meteor.types import AgentSpec, Budget

        ws = tmp_path / "ws"
        ws.mkdir()
        provider = ScriptedProvider(
            {
                "root": parse_replies([_delegate_call("子任务"), {"text": "第一轮答"}]),
                "researcher": parse_replies([{"text": "子结论"}]),
            }
        )
        startup = start_new_session(
            model="deepseek-chat",
            workspace=ws,
            provider=provider,
            tools=_tools(),
            spec=AgentSpec(
                name="root",
                model="deepseek-chat",
                boundary=Boundary(workspace=ws),
                budget=Budget(max_steps=10),
            ),
            state_dir=tmp_path / "state",
        )
        info = startup.info
        try:
            startup.agent.add_user_message("父任务")
            result = await run_agent(startup.agent, turn_id="t1")
            assert result.text == "第一轮答"
        finally:
            startup.close()

        # 恢复：共享日志里的树事件仍合法，还能继续跑
        restore_provider = ScriptedProvider({"root": parse_replies([{"text": "恢复后答"}])})
        restored = restore_agent(info, model=restore_provider, tools=_tools())
        try:
            restored.agent.add_user_message("恢复的问题")
            restored_result = await run_agent(restored.agent, turn_id="t2")
        finally:
            restored.close()
        assert restored_result.text == "恢复后答"

        # 分叉：前缀含 delegate 的树事件，分叉后可以继续跑
        fork_provider = ScriptedProvider({"root": parse_replies([{"text": "分叉后答"}])})
        forked = fork_agent(
            info,
            ForkPoint.before_user_message(1),
            model=fork_provider,
            tools=_tools(),
        )
        try:
            forked.agent.add_user_message("分支问题")
            forked_result = await run_agent(forked.agent, turn_id="tf")
        finally:
            forked.close()
        assert forked_result.text == "分叉后答"


class TestCliWiring:
    async def test_cli_session_path_has_delegate_tool(self, tmp_path: Path) -> None:
        """产品路径（CLI 会话主线）装配出的工具表里有 delegate——不只是单测夹具。"""
        from meteor.app.cli import create_agent
        from meteor.config import Config

        ws = tmp_path / "ws"
        ws.mkdir()
        config = Config(workspace=ws)
        agent = create_agent(config, provider=ScriptedProvider({}))  # type: ignore[arg-type]
        names = agent.tools.names()
        assert names[-1] == "register_tool"  # M7-13：自造工具 L2 的元工具排在最后
        assert names[-2] == "merge_worktree"
        assert names[-3] == "delegate"
        assert names[:4] == ("read_file", "write_file", "edit_file", "bash")

    def test_default_tool_registry_appends_delegate_after_builtins(self) -> None:
        from meteor.app.tool_wiring import default_tool_registry

        names = default_tool_registry().names()
        assert names == (
            "read_file",
            "write_file",
            "edit_file",
            "bash",
            "mark_context",
            "sweep_context",
            "delegate",
            "merge_worktree",
            "register_tool",
        )


class TestGuardInvariants:
    def test_loop_file_unchanged(self) -> None:
        lines = Path("src/meteor/agent/loop.py").read_text(encoding="utf-8").splitlines()
        assert len(lines) <= 300
        assert len(lines) < 291
