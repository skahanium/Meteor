"""M7-2 测试基座：按 agent 分配剧本的模型桩 + 树夹具。

验收点（M7-2 施工单）：

* 两个子智能体并发请求时，各自拿到**自己那条剧本**的第 N 步（断言归属，不靠时序）；
* 同一用例跑三次，事件序列与 token 数字**逐字段相同**（可复跑）；
* **不靠 sleep**——全部用事件 / 队列 / ``asyncio.Event`` 同步；
* 既有 2109 个用例零回归（本文件不改 ``FakeModel``，新增能力是独立模块）；
* 基座本身不引入新依赖；``basedpyright`` 0 error / 0 warning。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.agent.events import build_snapshot
from meteor.cancel import CancelToken
from meteor.context.log import InMemoryLog
from meteor.testing.script import parse_replies
from meteor.testing.scripted import (
    ScriptedAgentMissing,
    ScriptedProvider,
    build_stream_events,
    estimate_step_usage,
)
from meteor.testing.tree_harness import AgentTree, build_agent, small_tree
from meteor.types import (
    AgentSpec,
    AssistantMessageEvent,
    Boundary,
    Message,
    MessageDone,
    ModelRequest,
    TextDelta,
    TurnFinishedEvent,
    TurnStartedEvent,
    Usage,
)

# --------------------------------------------------------------------------- #
# 剧本工厂
# --------------------------------------------------------------------------- #


def _reply(text: str) -> list[Any]:
    """一步文本回复的剧本。"""
    return parse_replies([{"text": text}])


def _tool_then_text(tool: str, args: dict[str, Any], text: str) -> list[Any]:
    return parse_replies(
        [
            {"tool_calls": [{"id": f"c-{tool}", "name": tool, "arguments": args}]},
            {"text": text},
        ]
    )


def _make_request(agent_id: str, messages: tuple[Message, ...] = ()) -> ModelRequest:
    """直接构造一个带 ``cache_key=agent_id`` 的请求（不经过装配器）。"""
    return ModelRequest(
        system=(),
        messages=messages or (Message.user("你好"),),
        cache_key=agent_id,
    )


#: 事件里属于**计时测量**而不是状态的字段——确定性比较前剔除。
#: ``ts`` 与 ``duration_ms`` 都是墙钟读数，每次运行必然不同；
#: 这不是基座不"确定"，而是"状态里本来就不含时间"（M7-2 实测到的）。
NON_STATE_FIELDS = ("ts", "duration_ms")


def _drain(agent: AgentHandle) -> list[tuple[str, int, Any]]:
    """把事件变成可比较的元组（去掉计时字段；``seq`` 是事件身份，保留）。

    剔除 ``NON_STATE_FIELDS`` 之后，同一剧本 + 同一请求的两次运行必须**逐字段相同**。
    """
    out: list[tuple[str, int, Any]] = []
    for event in agent.log.events_for(agent.id):
        data = event.to_dict()
        for field in NON_STATE_FIELDS:
            data.pop(field, None)
        out.append((event.event_type, event.seq, data))
    return out


def _usage_of_agent(agent: AgentHandle) -> dict[str, Any]:
    """该 agent 全部 ``AssistantMessageEvent`` 的用量（逐字段可比）。"""
    totals: dict[str, int] = {}
    for event in agent.log.events_for(agent.id):
        if isinstance(event, AssistantMessageEvent):
            usage = event.usage
            for field in (
                "prompt_tokens",
                "completion_tokens",
                "total_tokens",
                "cached_tokens",
                "cache_creation_tokens",
            ):
                totals[field] = totals.get(field, 0) + int(getattr(usage, field))
    return totals


# --------------------------------------------------------------------------- #
# ScriptedProvider 的基本行为
# --------------------------------------------------------------------------- #


class TestScriptedProviderBasics:
    async def test_each_agent_gets_its_own_script(self) -> None:
        """每个 agent 自己那条剧本、自己的序号——互不干扰。"""
        provider = ScriptedProvider(
            {
                "root": _reply("根的回答"),
                "a": _reply("A 的回答"),
                "b": _reply("B 的回答"),
            }
        )
        root = build_agent(provider, agent_id="root", workspace=Path("/tmp"))
        a = build_agent(provider, agent_id="a", parent_id="root", workspace=Path("/tmp"))
        b = build_agent(provider, agent_id="b", parent_id="root", workspace=Path("/tmp"))

        result_root = await run_agent(root, turn_id="t-root")
        result_a = await run_agent(a, turn_id="t-a")
        result_b = await run_agent(b, turn_id="t-b")

        assert result_root.text == "根的回答"
        assert result_a.text == "A 的回答"
        assert result_b.text == "B 的回答"
        assert provider.step_count("root") == 1
        assert provider.step_count("a") == 1
        assert provider.step_count("b") == 1
        assert provider.remaining("root") == 0

    async def test_script_exhausted_is_loud(self) -> None:
        """剧本耗尽显式失败（不悄悄给空回复）。"""
        from meteor.testing.script import ScriptExhausted

        provider = ScriptedProvider({"a": _reply("只有一步")})
        request = _make_request("a")
        async for _ in provider.stream(request, CancelToken()):
            pass
        with pytest.raises(ScriptExhausted):
            async for _ in provider.stream(request, CancelToken()):
                pass

    async def test_unknown_agent_is_loud(self) -> None:
        """未知 agent 显式失败（不猜、不回落到别家的剧本）。"""
        provider = ScriptedProvider({"a": _reply("x")})
        with pytest.raises(ScriptedAgentMissing, match="nobody"):
            async for _ in provider.stream(_make_request("nobody"), CancelToken()):
                pass

    async def test_missing_cache_key_is_loud(self) -> None:
        """没有 cache_key 就不知道该读谁那条剧本——显式失败。"""
        provider = ScriptedProvider({"a": _reply("x")})
        request = ModelRequest(system=(), messages=(Message.user("hi"),))
        with pytest.raises(ScriptedAgentMissing, match="cache_key"):
            async for _ in provider.stream(request, CancelToken()):
                pass

    async def test_fault_step_is_rejected_with_dedicated_error(self) -> None:
        """剧本里的故障步骤显式拒绝（独立异常类，不与"缺剧本"混为一谈）。"""
        from meteor.testing.script import parse_script
        from meteor.testing.scripted import ScriptedFaultUnsupported

        steps = parse_script([{"type": "fault", "fault": "timeout"}])
        provider = ScriptedProvider({"a": steps})
        with pytest.raises(ScriptedFaultUnsupported, match="故障"):
            async for _ in provider.stream(_make_request("a"), CancelToken()):
                pass

    async def test_cancel_before_stream_raises(self) -> None:
        """已取消的令牌：stream 立刻抛 CancelError（不出事件）。"""
        from meteor.cancel import CancelError

        provider = ScriptedProvider({"a": _reply("x")})
        cancel = CancelToken()
        cancel.cancel("user_cancelled")
        with pytest.raises(CancelError):
            async for _ in provider.stream(_make_request("a"), cancel):
                pass


# --------------------------------------------------------------------------- #
# 并发归属：两个子智能体各拿自己那条剧本的第 N 步
# --------------------------------------------------------------------------- #


class TestConcurrentAttribution:
    async def test_two_children_concurrently_get_their_own_steps(self) -> None:
        """两个子智能体并发请求：A 拿到 A 的剧本、B 拿到 B 的剧本（断言归属，不靠时序）。"""
        provider = ScriptedProvider(
            {
                "child-a": parse_replies(
                    [{"text": "A-1"}, {"text": "A-2"}]
                ),
                "child-b": parse_replies(
                    [{"text": "B-1"}, {"text": "B-2"}]
                ),
            }
        )
        a = build_agent(provider, agent_id="child-a", parent_id="root", workspace=Path("/tmp"))
        b = build_agent(provider, agent_id="child-b", parent_id="root", workspace=Path("/tmp"))

        # 两个子智能体并发跑：用 gather 同时提交，不规定谁先到。
        await asyncio.gather(
            run_agent(a, turn_id="ta-1"),
            run_agent(b, turn_id="tb-1"),
        )
        await asyncio.gather(
            run_agent(a, turn_id="ta-2"),
            run_agent(b, turn_id="tb-2"),
        )

        a_requests = provider.requests.get("child-a", [])
        b_requests = provider.requests.get("child-b", [])
        assert [item.step.text for item in a_requests] == ["A-1", "A-2"]
        assert [item.step.text for item in b_requests] == ["B-1", "B-2"]
        # 请求记录里的 agent_id 归属必须严格对上
        assert all(item.agent_id == "child-a" for item in a_requests)
        assert all(item.agent_id == "child-b" for item in b_requests)
        # 事件里的归属也不能串
        assert all(e.agent_id == "child-a" for e in a.log.events_for("child-a"))
        assert all(e.agent_id == "child-b" for e in b.log.events_for("child-b"))

    async def test_interleaved_requests_do_not_cross_agents(self) -> None:
        """交错请求（A1 → B1 → A2 → B2）：序号按各自 agent 推进，不按全局。"""
        provider = ScriptedProvider(
            {
                "a": parse_replies([{"text": "a1"}, {"text": "a2"}]),
                "b": parse_replies([{"text": "b1"}, {"text": "b2"}]),
            }
        )

        async def pull(agent_id: str) -> str:
            async for event in provider.stream(_make_request(agent_id), CancelToken()):
                if isinstance(event, MessageDone):
                    return "done"
                if isinstance(event, TextDelta):
                    return event.text
            raise AssertionError("没有拿到文本")

        # 明确按 A1 → B1 → A2 → B2 的次序逐个拉（不并发，但仍交错）。
        assert await pull("a") == "a1"
        assert await pull("b") == "b1"
        assert await pull("a") == "a2"
        assert await pull("b") == "b2"
        assert [item.index for item in provider.requests["a"]] == [1, 2]
        assert [item.index for item in provider.requests["b"]] == [1, 2]

    async def test_tool_round_trip_per_agent(self) -> None:
        """带工具调用的两步循环：一个 agent 的工具往返不影响另一个的序号。"""
        provider = ScriptedProvider(
            {
                "root": _tool_then_text("bash", {"command": "echo hi"}, "根做完"),
                "child": _reply("子做完"),
            }
        )
        tree = AgentTree(workspace=Path("/tmp"), provider=provider)
        root = tree.root()
        child = tree.child("child")

        root_result = await run_agent(root, turn_id="t-root")
        child_result = await run_agent(child, turn_id="t-child")

        assert root_result.text == "根做完"
        assert root_result.steps == 2
        assert child_result.text == "子做完"
        assert provider.step_count("root") == 2
        assert provider.step_count("child") == 1


# --------------------------------------------------------------------------- #
# 确定性可复跑：同一用例跑三次逐字段相同
# --------------------------------------------------------------------------- #


class TestDeterminism:
    async def _run_once(self, provider: ScriptedProvider, log: InMemoryLog, tmp_path: Path) -> tuple[list[Any], dict[str, int]]:
        root = build_agent(
            provider,
            agent_id="root",
            workspace=tmp_path,
            logs=log,
            max_steps=5,
        )
        root.add_user_message("问一句")
        result = await run_agent(root, turn_id="t-1")
        assert result.finish_reason in ("stop", "tool_calls")
        return _drain(root), _usage_of_agent(root)

    async def test_same_case_three_times_identical(self, tmp_path: Path) -> None:
        """同一剧本 + 同一请求跑三次：事件序列与 token 数字逐字段相同。

        ※ 时间戳 ``ts`` 是唯一每次不同的字段——它不是状态，比较前剔除（`_drain`）。
        """
        def make_provider() -> ScriptedProvider:
            return ScriptedProvider(
                {"root": _tool_then_text("bash", {"command": "echo 1"}, "完成")}
            )

        runs: list[tuple[list[Any], dict[str, int]]] = []
        for _ in range(3):
            log = InMemoryLog()
            runs.append(await self._run_once(make_provider(), log, tmp_path))

        for index in range(1, 3):
            assert runs[index] == runs[0], (
                f"第 {index + 1} 次运行与第 1 次不一致：事件序列或用量不同"
            )

    async def test_prefix_cache_is_per_agent(self, tmp_path: Path) -> None:
        """交错请求下前缀缓存**按 agent 分别模拟**——别的 agent 请求过不会让 a 的命中归零。"""

        async def pull(provider: ScriptedProvider, agent_id: str, messages: tuple[Message, ...]) -> Usage:
            async for event in provider.stream(
                _make_request(agent_id, messages), CancelToken()
            ):
                if isinstance(event, MessageDone):
                    return event.usage
            raise AssertionError("没有拿到 MessageDone")

        provider = ScriptedProvider(
            {
                "a": parse_replies([{"text": "a1"}, {"text": "a2"}]),
                "b": parse_replies([{"text": "b1"}]),
            }
        )
        first_messages = (Message.user("同一个开头"),)
        second_messages = (Message.user("同一个开头"), Message.assistant("好的"), Message.user("再问一句"))

        first = await pull(provider, "a", first_messages)
        assert first.cached_tokens == 0, "第一次请求不应命中缓存"
        assert first.cache_creation_tokens == 0, "未命中不是缓存创建（生产口径）"

        # a 的两次请求之间插进 b 的一次请求：a 的前缀命中不能因此归零
        await pull(provider, "b", (Message.user("另一个开头"),))
        second = await pull(provider, "a", second_messages)
        assert second.cached_tokens > 0, "前缀未变的后一条请求应命中缓存"
        assert second.cache_creation_tokens == 0

    def test_estimate_step_usage_is_deterministic(self) -> None:
        """``estimate_step_usage`` 是纯函数：同输入同输出，不读时间与随机数。"""
        step = parse_replies([{"text": "ok"}])[0]
        request = _make_request("root")
        a = estimate_step_usage(request, step, None)
        b = estimate_step_usage(request, step, None)
        assert a == b
        assert a.prompt_tokens > 0 and a.completion_tokens > 0

    def test_build_stream_events_is_fixed_order(self) -> None:
        """事件展开顺序固定：ReasoningDelta → TextDelta → 工具调用 → MessageDone。"""
        step = parse_replies(
            [
                {
                    "reasoning": "想一下",
                    "text": "答",
                    "tool_calls": [{"id": "c1", "name": "bash", "arguments": {"command": "ls"}}],
                }
            ]
        )[0]
        events = build_stream_events(step, Usage(prompt_tokens=10, completion_tokens=5))
        kinds = [type(e).__name__ for e in events]
        assert kinds == ["ReasoningDelta", "TextDelta", "ToolCallDelta", "MessageDone"]
        assert isinstance(events[-1], MessageDone)
        assert events[-1].finish_reason == "tool_calls"
        # 再调一次逐字段相同
        again = build_stream_events(step, Usage(prompt_tokens=10, completion_tokens=5))
        assert events == again


# --------------------------------------------------------------------------- #
# 树夹具
# --------------------------------------------------------------------------- #


class TestTreeHarness:
    def test_small_tree_has_root_and_two_children(self, tmp_path: Path) -> None:
        provider = ScriptedProvider({})
        tree = small_tree(provider, tmp_path)
        assert set(tree.agents) == {"root", "a", "b"}
        assert tree.parent_of("root") is None
        assert tree.parent_of("a") == "root"
        assert tree.parent_of("b") == "root"
        assert tree.by_child("root") == ("a", "b")
        assert tree.by_child(None) == ("root",)

    def test_child_max_depth_decrements(self, tmp_path: Path) -> None:
        provider = ScriptedProvider({})
        tree = AgentTree(workspace=tmp_path, provider=provider, start_depth=3)
        tree.root()
        tree.child("a")
        tree.child("a1", parent="a")
        assert tree.agents["root"].spec.max_depth == 3
        assert tree.agents["a"].spec.max_depth == 2
        assert tree.agents["a1"].spec.max_depth == 1

    def test_depth_never_goes_negative(self, tmp_path: Path) -> None:
        """``max_depth`` 不会变成负数（``max(0, parent - 1)``）。"""
        provider = ScriptedProvider({})
        tree = AgentTree(workspace=tmp_path, provider=provider, start_depth=1)
        tree.root()
        tree.child("a")
        tree.child("a1", parent="a")
        assert tree.agents["a"].spec.max_depth == 0
        assert tree.agents["a1"].spec.max_depth == 0

    def test_all_nodes_share_one_log(self, tmp_path: Path) -> None:
        """树里所有节点共用同一个日志（``validate_log`` 的序号连续性要求）。"""
        provider = ScriptedProvider({})
        tree = small_tree(provider, tmp_path)
        assert tree.agents["root"].log is tree.log
        assert tree.agents["a"].log is tree.log
        assert tree.agents["b"].log is tree.log

    def test_events_of_filters_by_agent(self, tmp_path: Path) -> None:
        provider = ScriptedProvider({})
        tree = small_tree(provider, tmp_path)
        tree.agents["root"].add_user_message("根问")
        tree.agents["a"].add_user_message("A 问")
        assert len(tree.events_of("root")) == 1
        assert len(tree.events_of("a")) == 1
        assert tree.events_of("nobody") == ()

    async def test_log_from_tree_passes_validate_log(self, tmp_path: Path) -> None:
        """树里两个 agent 各跑一轮后，共享日志仍然通过 ``validate_log``（seq 连续、血缘自洽）。"""
        from meteor.context.recovery import validate_log

        provider = ScriptedProvider(
            {"root": _reply("根答"), "a": _reply("A 答")}
        )
        tree = small_tree(provider, tmp_path)
        root = tree.agents["root"]
        child = tree.agents["a"]
        root.add_user_message("根问")
        await run_agent(root, turn_id="t-root")
        # 子智能体的事件必须在父之后出现（血缘不能倒置）；子 turn 嵌在父 turn 内
        # （M7-9 不变量 8）——与 delegate 在父的工具调用里执行子循环同形。
        root.record(TurnStartedEvent(agent_id="root", turn_id="t-root-2"))
        child.add_user_message("A 问")
        await run_agent(child, turn_id="t-a")
        root.record(TurnFinishedEvent(agent_id="root", turn_id="t-root-2", finish_reason="stop"))

        problems = validate_log(tree.log.all_events())
        assert problems == [], f"共享日志不合法：{problems}"
        # 血缘指针真的写进事件里了
        child_events = [e for e in tree.log.all_events() if e.agent_id == "a"]
        assert child_events, "子智能体应该留下事件"
        assert all(e.parent_id == "root" for e in child_events), (
            "子智能体的每条事件都应带 parent_id='root'"
        )

    def test_tree_harness_wires_real_parent_child_pointers(self, tmp_path: Path) -> None:
        """``AgentTree`` 与 ``agent/tree.py`` 同形：父子句柄、深度、取消令牌都接上。"""
        provider = ScriptedProvider({})
        tree = AgentTree(workspace=tmp_path, provider=provider, start_depth=3)
        tree.root()
        a = tree.child("a")
        a1 = tree.child("a1", parent="a")
        root = tree.agents["root"]

        assert a.parent is root and a in root.children
        assert a1.parent is a and a1 in a.children
        assert a.depth == 1 and a1.depth == 2
        assert a.cancel is not root.cancel
        root.cancel.cancel("父取消")
        assert a.cancel.is_cancelled and a1.cancel.is_cancelled

    def test_build_agent_standalone(self, tmp_path: Path) -> None:
        """``build_agent`` 可独立使用（不经过树）。"""
        provider = ScriptedProvider({})
        agent = build_agent(
            provider,
            agent_id="solo",
            parent_id="root",
            workspace=tmp_path,
            max_steps=7,
        )
        assert agent.id == "solo"
        assert agent.parent_id == "root"
        assert agent.spec.budget.max_steps == 7
        assert isinstance(agent.model, ScriptedProvider)


# --------------------------------------------------------------------------- #
# 不靠 sleep：确定性同步原语
# --------------------------------------------------------------------------- #


class TestNoSleepDiscipline:
    """验收标准「不靠 sleep」的守门：M7 的测试文件不用 ``sleep`` 调用做同步。

    用 AST 检查**全部** ``tests/test_m7_*.py``（不只本文件）：``from time import sleep`` /
    ``from asyncio import sleep`` / ``import time as t`` 之后的 ``t.sleep`` / 任何 ``sleep(...)``
    调用（含裸名 ``sleep(0)``）都算。``asyncio.sleep(0)`` 只是让出事件循环，不算同步手段，
    是唯一允许的写法；``time.monotonic()`` 这类只读时钟不在禁止之列。
    """

    @staticmethod
    def _sleep_offenders(path: Path) -> list[str]:
        import ast

        tree = ast.parse(path.read_text(encoding="utf-8"))
        found: list[str] = []
        banned_names: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "time" and (alias.asname or alias.name) != "time":
                        banned_names.add(alias.asname or alias.name)
            if isinstance(node, ast.ImportFrom) and node.module in ("time", "asyncio"):
                for alias in node.names:
                    if alias.name == "sleep":
                        banned_names.add(alias.asname or alias.name)
                        found.append(f"{path.name}:{node.lineno}: from {node.module} import sleep")
            if isinstance(node, ast.Call):
                target = node.func
                if isinstance(target, ast.Attribute) and target.attr == "sleep":
                    if (
                        isinstance(target.value, ast.Name)
                        and target.value.id == "asyncio"
                        and node.args
                        and isinstance(node.args[0], ast.Constant)
                        and node.args[0].value == 0
                    ):
                        continue  # asyncio.sleep(0)：让出事件循环，允许
                    found.append(f"{path.name}:{node.lineno}: {ast.unparse(node)}")
                elif isinstance(target, ast.Name) and target.id in banned_names | {"sleep"}:
                    found.append(f"{path.name}:{node.lineno}: {ast.unparse(node)}")
        return found

    def test_no_sleep_calls_in_any_m7_test_file(self) -> None:
        offenders: list[str] = []
        for path in sorted(Path(__file__).parent.glob("test_m7_*.py")):
            offenders.extend(self._sleep_offenders(path))
        assert not offenders, f"M7 测试不应靠 sleep 同步：{offenders}"

    async def test_concurrent_tasks_are_synced_by_events_not_time(self) -> None:
        """并发用例用 ``asyncio.gather`` 与事件驱动同步，不靠 ``sleep`` 猜时序。"""
        provider = ScriptedProvider(
            {
                "a": parse_replies([{"text": "a"} for _ in range(5)]),
                "b": parse_replies([{"text": "b"} for _ in range(5)]),
            }
        )
        tree = AgentTree(workspace=Path("/tmp"), provider=provider)
        a = tree.child("a", parent=None)
        b = tree.child("b", parent=None)

        finished: list[str] = []

        async def worker(agent: AgentHandle) -> None:
            for turn in range(5):
                await run_agent(agent, turn_id=f"{agent.id}-t{turn}")
            finished.append(agent.id)

        # 两个 worker 并发跑满 5 轮：靠 gather 等待全部完成，不设 sleep。
        await asyncio.gather(worker(a), worker(b))
        assert sorted(finished) == ["a", "b"]
        assert provider.step_count("a") == 5
        assert provider.step_count("b") == 5


# --------------------------------------------------------------------------- #
# 身份与装配器接线
# --------------------------------------------------------------------------- #


class TestAssemblerWiring:
    async def test_assembler_fills_cache_key_with_agent_id(self, tmp_path: Path) -> None:
        """``DefaultContextAssembler`` 把 ``cache_key`` 填成 ``agent_id``——ScriptedProvider 的
        身份推导依赖这一点（``context/assembler.py:124``）。"""
        from meteor.context.assembler import DefaultContextAssembler
        from meteor.tools import create_builtin_registry

        spec = AgentSpec(
            name="root", model="deepseek-chat", boundary=Boundary(workspace=tmp_path)
        )
        request = DefaultContextAssembler().assemble(
            InMemoryLog(), "root", spec, create_builtin_registry().specs()
        )
        assert request.cache_key == "root"

    async def test_restored_agent_projection_keeps_agent_id_as_cache_key(
        self, tmp_path: Path
    ) -> None:
        """恢复路径的投影同样带 ``cache_key = agent_id``（会话恢复回归）。"""
        from meteor.context.assembler import DefaultContextAssembler

        spec = AgentSpec(
            name="root", model="deepseek-chat", boundary=Boundary(workspace=tmp_path)
        )
        log = InMemoryLog()
        log.append(
            TurnStartedEvent(agent_id="root", parent_id=None, turn_id="t1")
        )
        request = DefaultContextAssembler().assemble(log, "root", spec, ())
        assert request.cache_key == "root"

    async def test_snapshot_from_tree_node(self, tmp_path: Path) -> None:
        """``build_snapshot`` 对树节点仍然可用（单节点快照语义；树级快照见 M7-3 的 ``TreeSnapshot``）。"""
        provider = ScriptedProvider({"a": _reply("A 答")})
        tree = small_tree(provider, tmp_path)
        agent = tree.agents["a"]
        agent.add_user_message("问")
        await run_agent(agent, turn_id="ta")
        snap = build_snapshot(
            agent_id=agent.id,
            parent_id=agent.parent_id,
            name=agent.spec.name,
            log=agent.log,
            status=agent.status,
            step=agent.step,
        )
        assert snap.agent_id == "a"
        assert snap.parent_id == "root"
        assert snap.usage.prompt_tokens > 0
        assert snap.status == "completed"


# --------------------------------------------------------------------------- #
# 恢复 / 分叉回归（真实落盘会话 + 真实 restore_agent / fork_agent）
# --------------------------------------------------------------------------- #


class TestRestoreAndForkRegression:
    """通用六项里的「恢复 / 分叉回归」：用真实 ``restore_agent`` / ``fork_agent``
    跑一轮，确认 ``ScriptedProvider`` 与树夹具在两条路径上都成立。"""

    def _write_session(self, tmp_path: Path) -> Any:
        """建一个落盘会话并写一轮两事件（user + turn）。"""
        from meteor.context import FileSessionLog
        from meteor.session import new_session
        from meteor.types import TurnFinishedEvent, UserMessageEvent

        workspace = tmp_path / "ws"
        workspace.mkdir(exist_ok=True)
        info = new_session(
            model="deepseek-chat", workspace=workspace, state_dir=tmp_path / "state"
        )
        log = FileSessionLog(info.events_path)
        log.append(UserMessageEvent(agent_id="root", message=Message.user("第一问")))
        log.append(TurnStartedEvent(agent_id="root", turn_id="t1"))
        log.append(
            TurnFinishedEvent(
                agent_id="root", turn_id="t1", finish_reason="stop", usage=Usage()
            )
        )
        log.close()
        return info

    async def test_restored_agent_works_with_scripted_provider(self, tmp_path: Path) -> None:
        """恢复出的句柄用 ``ScriptedProvider`` 继续一轮：身份推导仍按 ``agent_id``。"""
        from meteor.agent import restore_agent
        from meteor.tools import create_builtin_registry

        info = self._write_session(tmp_path)
        provider = ScriptedProvider({"root": _reply("恢复后的新回答")})

        with restore_agent(
            info, model=provider, tools=create_builtin_registry()
        ) as agent:
            agent.add_user_message("恢复后的问题")
            result = await run_agent(agent, turn_id="t2")

        assert result.text == "恢复后的新回答"
        assert provider.step_count("root") == 1
        assert provider.requests["root"][0].agent_id == "root"
        # 恢复后的请求同样由装配器填了 cache_key
        assert provider.requests["root"][0].request.cache_key == "root"

    async def test_forked_agent_works_with_scripted_provider(self, tmp_path: Path) -> None:
        """分叉出的句柄用 ``ScriptedProvider`` 跑一轮：分叉点之前的日志不重放、剧本从第 1 步开始。"""
        from meteor.agent import fork_agent
        from meteor.context import ForkPoint
        from meteor.tools import create_builtin_registry

        info = self._write_session(tmp_path)
        provider = ScriptedProvider({"root": _reply("分叉上的回答")})

        forked = fork_agent(
            info,
            ForkPoint.before_user_message(1),
            model=provider,
            tools=create_builtin_registry(),
        )
        try:
            forked.agent.add_user_message("分支上的问题")
            result = await run_agent(forked.agent, turn_id="tf")
        finally:
            forked.close()

        assert result.text == "分叉上的回答"
        assert provider.step_count("root") == 1
        # 分叉后投影的请求里不应该带上原会话第二轮的事件
        sent = provider.requests["root"][0].request
        assert sent.cache_key == "root"
        assert sent.messages, "分叉后的请求应包含用户消息"

    async def test_tree_log_is_valid_after_interleaved_children(self, tmp_path: Path) -> None:
        """两个子智能体交错跑完后共享日志仍通过 ``validate_log``（序号连续 + 血缘自洽）。"""
        from meteor.context.recovery import validate_log

        provider = ScriptedProvider(
            {
                "root": _reply("根答"),
                "a": _reply("A 答"),
                "b": _reply("B 答"),
            }
        )
        tree = small_tree(provider, tmp_path)
        root = tree.agents["root"]
        a = tree.agents["a"]
        b = tree.agents["b"]

        root.add_user_message("根问")
        await run_agent(root, turn_id="t-root")
        # 两个子智能体的 turn 都嵌在父的同一个 turn 内（M7-9 不变量 8）；
        # 兄弟之间交错是允许的——各自都完整嵌在祖先的 turn 里。
        root.record(TurnStartedEvent(agent_id="root", turn_id="t-root-2"))
        a.add_user_message("A 问")
        b.add_user_message("B 问")
        await asyncio.gather(
            run_agent(a, turn_id="t-a"),
            run_agent(b, turn_id="t-b"),
        )
        root.record(TurnFinishedEvent(agent_id="root", turn_id="t-root-2", finish_reason="stop"))

        problems = validate_log(tree.log.all_events())
        assert problems == [], f"交错子智能体后共享日志不合法：{problems}"
        # 子智能体的事件都带 parent_id="root"
        for agent in (a, b):
            events = [e for e in tree.log.all_events() if e.agent_id == agent.id]
            assert events
            assert all(e.parent_id == "root" for e in events)
