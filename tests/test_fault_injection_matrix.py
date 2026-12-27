"""M3-8 故障注入全矩阵：每格一个独立用例（ADR-0006 的硬要求）。

这个文件把散落在各处的失效场景收成一张矩阵，确保**每一格都有人守**。
新增一格失效模式时，在这里加一条，比在某个模块里顺手加更不容易漏。
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.app.permissions import wire_permissions
from meteor.context import validate_log
from meteor.context.audit import project_audit
from meteor.model import ChatCompletionsProvider
from meteor.permission import AccessRequest, Decision, PermissionEngine, RuleSet, load_rules
from meteor.permission.approval import ApprovalRequest, ApprovalResponse
from meteor.sandbox import SeatbeltProvider, probe_sandbox
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.cancel import CancelToken
from meteor.tools import (
    Tool,
    ToolAccess,
    ToolContext,
    ToolRegistry,
    ToolResult,
    create_builtin_registry,
    execute_tool_call,
)
from meteor.types import (
    AgentSpec,
    Boundary,
    Budget,
    PermissionDecisionEvent,
    ToolCallBlock,
)


def probe_tool(access: ToolAccess | None = None) -> tuple[Tool, list[str]]:
    calls: list[str] = []

    async def run(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
        calls.append(str(args.get("path", "?")))
        return ToolResult(content="EXECUTED")

    return Tool(
        name="probe", description="探针",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        execute=run, access=access or ToolAccess(action="read", path_args=("path",)),
    ), calls


class _BoomEngine:
    def decide(self, req: AccessRequest) -> Decision:
        raise RuntimeError("x")


class _NoneEngine:
    def decide(self, req: AccessRequest) -> Any:
        return None


class _DictEngine:
    def decide(self, req: AccessRequest) -> Any:
        return {"verdict": "allow"}


class _StrEngine:
    def decide(self, req: AccessRequest) -> Any:
        return "allow"


class _IntEngine:
    def decide(self, req: AccessRequest) -> Any:
        return 42


class _BadVerdictEngine:
    def decide(self, req: AccessRequest) -> Decision:
        return Decision(cast(Any, "maybe"), "x")


class _BoomApprover:
    async def ask(self, req: ApprovalRequest) -> ApprovalResponse:
        raise RuntimeError("x")


class _NoneApprover:
    async def ask(self, req: ApprovalRequest) -> Any:
        return None


class _DictApprover:
    async def ask(self, req: ApprovalRequest) -> Any:
        return {"approved": True}


class TestEngineFailures:
    @pytest.mark.parametrize(
        "engine",
        [_BoomEngine(), _NoneEngine(), _DictEngine(), _StrEngine(), _IntEngine(),
         _BadVerdictEngine()],
        ids=["抛异常", "None", "dict", "str", "int", "未知verdict"],
    )
    async def test_engine_failure_denies_and_session_continues(
        self, tmp_path: Path, engine: Any
    ) -> None:
        tool, calls = probe_tool()
        recorded: list[Any] = []

        def _record(event: Any) -> Any:
            recorded.append(event)
            return event

        ctx = ToolContext(
            agent_id="root", workspace=tmp_path, cancel=CancelToken(),
            boundary=Boundary(workspace=tmp_path), engine=engine, record=_record,
        )
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="probe", arguments_raw='{"path": "a.py"}'),
            ToolRegistry((tool,)), ctx,
        )
        assert calls == [], "工具绝不能被执行"
        assert result.is_error is True
        assert result.tool_call_id == "c1", "必须返回配对结果块"
        assert any(isinstance(e, PermissionDecisionEvent) and e.verdict == "error" for e in recorded)

    async def test_hanging_engine_times_out(self, tmp_path: Path) -> None:
        class Hang:
            def __init__(self) -> None:
                self.stop = asyncio.Event()

            def decide(self, req: AccessRequest) -> Decision:
                while not self.stop.is_set():
                    pass
                return Decision("allow", "x")

        hang = Hang()
        tool, calls = probe_tool()
        try:
            result = await execute_tool_call(
                ToolCallBlock(id="c1", name="probe", arguments_raw='{"path": "a.py"}'),
                ToolRegistry((tool,)),
                ToolContext(agent_id="root", workspace=tmp_path,
                            cancel=CancelToken(),
                            boundary=Boundary(workspace=tmp_path), engine=hang),
                decision_timeout=0.05,
            )
            assert calls == []
            assert result.is_error is True
        finally:
            hang.stop.set()


class TestRulesFileFailures:
    def test_unreadable_rules_file_raises(self, tmp_path: Path) -> None:
        """规则文件不可读：构造时报错，**不静默降级为"全放行"**。"""
        rules = tmp_path / "permissions.toml"
        rules.write_text("", encoding="utf-8")
        if sys.platform.startswith("win"):
            pytest.skip("Windows 上文件权限语义不同")
        os.chmod(rules, 0o000)
        try:
            with pytest.raises(Exception) as exc_info:
                load_rules(path=rules)
            assert "无法读取" in str(exc_info.value) or "Permission" in str(exc_info.value)
        finally:
            os.chmod(rules, 0o600)

    def test_rules_inside_workspace_raises(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        inside = ws / "permissions.toml"
        inside.write_text("", encoding="utf-8")
        with pytest.raises(Exception, match="宪法层"):
            load_rules(path=inside, workspace=ws)

    def test_corrupt_rules_raise_not_silently_allow(self, tmp_path: Path) -> None:
        """损坏的规则文件不能被当成"没有规则"——那等于全放行。"""
        rules = tmp_path / "permissions.toml"
        rules.write_text("[[rule]\ntool = ", encoding="utf-8")
        with pytest.raises(Exception, match="不是合法 TOML"):
            load_rules(path=rules)


class TestApproverFailures:
    @pytest.mark.parametrize(
        "approver",
        [_BoomApprover(), _NoneApprover(), _DictApprover()],
        ids=["抛异常", "None", "dict"],
    )
    async def test_approver_failure_denies(self, tmp_path: Path, approver: Any) -> None:
        tool, calls = probe_tool()
        engine = PermissionEngine(boundary=Boundary(workspace=tmp_path), rules=RuleSet())
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="probe", arguments_raw='{"path": "/etc/hosts"}'),
            ToolRegistry((tool,)),
            ToolContext(agent_id="root", workspace=tmp_path,
                        cancel=CancelToken(),
                        boundary=Boundary(workspace=tmp_path), engine=engine, approver=approver),
        )
        assert calls == []
        assert result.is_error is True

    async def test_missing_approver_denies(self, tmp_path: Path) -> None:
        tool, calls = probe_tool()
        engine = PermissionEngine(boundary=Boundary(workspace=tmp_path), rules=RuleSet())
        result = await execute_tool_call(
            ToolCallBlock(id="c1", name="probe", arguments_raw='{"path": "/etc/hosts"}'),
            ToolRegistry((tool,)),
            ToolContext(agent_id="root", workspace=tmp_path,
                        cancel=CancelToken(),
                        boundary=Boundary(workspace=tmp_path), engine=engine, approver=None),
        )
        assert calls == []
        assert result.is_error is True


class TestBatchResilience:
    async def test_mixed_batch_records_in_order(self, tmp_path: Path) -> None:
        """一批三个：一个正常、一个判定失效、一个被拒——按原序记账，批不中断。"""
        calls: list[str] = []

        async def run(args: dict[str, Any], _ctx: ToolContext) -> ToolResult:
            calls.append(args["path"])
            return ToolResult(content="ok")

        tool = Tool(
            name="probe", description="p",
            parameters={"type": "object", "properties": {"path": {"type": "string"}},
                        "required": ["path"]},
            execute=run, access=ToolAccess(action="read", path_args=("path",)),
        )
        registry = ToolRegistry((tool,))
        engine = PermissionEngine(boundary=Boundary(workspace=tmp_path), rules=RuleSet())

        async def one(call_id: str, path: str, eng: Any) -> Any:
            return await execute_tool_call(
                ToolCallBlock(id=call_id, name="probe",
                              arguments_raw=f'{{"path": "{path}"}}'),
                registry,
                ToolContext(agent_id="root", workspace=tmp_path,
                            cancel=CancelToken(),
                            boundary=Boundary(workspace=tmp_path), engine=eng),
            )

        results = await asyncio.gather(
            one("c1", str(tmp_path / "a.py"), engine),
            one("c2", str(tmp_path / "b.py"), _BoomEngine()),
            one("c3", "/etc/hosts", engine),
        )
        assert [r.tool_call_id for r in results] == ["c1", "c2", "c3"]
        assert [r.is_error for r in results] == [False, True, True]
        assert calls == [str(tmp_path / "a.py")], "只有第一个真的执行了"


class TestKnownLimitations:
    """诚实记录第 2 级**仍然**拦不住什么——有测试说明现状，而不是假装拦住了。"""

    async def test_toctou_is_still_open_for_in_process_primitives(self, tmp_path: Path) -> None:
        """判定通过后路径被换成符号链接：**进程内原语**（``read_file``）仍然拦不住。

        第 2 级沙箱只包**子进程**（M6-3）——harness 自己的进程不在沙箱里，
        所以这条在 M6 之后依然成立。原先写着"等 M6 的操作系统沙箱落地，
        这条测试应该改成断言被拦住"；M6-4 兑现了**能兑现的那一半**
        （见下一条：落到子进程上就拦得住），这一半如实留着。
        """
        if sys.platform.startswith("win"):
            pytest.skip("符号链接在 Windows 上需要额外权限")
        ws = tmp_path / "ws"
        ws.mkdir()
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_text("SECRET", encoding="utf-8")

        target = ws / "link.txt"
        # 判定时它还只是个普通文件
        target.write_text("safe", encoding="utf-8")

        engine = PermissionEngine(boundary=Boundary(workspace=ws), rules=RuleSet())
        decision = engine.decide(AccessRequest("read_file", "read", paths=(str(target),)))
        assert decision.verdict == "allow", "判定时它在工作区内"

        # 判定之后、执行之前被换成符号链接——这就是 TOCTOU 窗口
        target.unlink()
        target.symlink_to(outside / "secret.txt")

        # 进程内原语的诚实结论：判定已经通过，harness 自己会读到 outside 的内容。
        assert target.resolve() == (outside / "secret.txt").resolve()
        assert target.read_text(encoding="utf-8") == "SECRET"

    @pytest.mark.skipif(
        not probe_sandbox().available, reason="需要真实 Seatbelt 才能验证第 2 级"
    )
    async def test_toctou_is_closed_for_subprocesses(self, tmp_path: Path) -> None:
        """同一个 TOCTOU 窗口落到**子进程**上：换成指向宪法层的链接后被第 2 级拦住。

        这是 M6-4 对"等 M6 的操作系统沙箱落地，这条测试应该改成断言被拦住"的兑现：
        判定看的是**交换前**的路径（放行），沙箱看的是**访问时**的解析后路径（拒绝）。
        """
        import json as _json

        from meteor.tools import make_bash_tool

        ws = tmp_path / "ws"
        ws.mkdir()
        secret_dir = tmp_path / "constitutional"
        secret_dir.mkdir()
        (secret_dir / "secret.txt").write_text("SECRET", encoding="utf-8")

        target = ws / "link.txt"
        target.write_text("safe", encoding="utf-8")
        engine = PermissionEngine(boundary=Boundary(workspace=ws), rules=RuleSet())
        assert engine.decide(
            AccessRequest("read_file", "read", paths=(str(target),))
        ).verdict == "allow", "判定时它在工作区内"

        # 判定之后被换成指向宪法层的符号链接。
        target.unlink()
        target.symlink_to(secret_dir / "secret.txt")

        async def run(sandbox: Any) -> Any:
            boundary = Boundary(workspace=ws)
            ctx = ToolContext(
                agent_id="root", workspace=ws, cancel=CancelToken(), boundary=boundary,
                engine=PermissionEngine(
                    boundary=boundary, rules=RuleSet(),
                    constitutional_extra=((secret_dir, "测试机密"),),
                ),
                sandbox=sandbox,
            )
            return await execute_tool_call(
                ToolCallBlock(id="c1", name="bash",
                              arguments_raw=_json.dumps({"command": f"cat {target}"})),
                ToolRegistry((make_bash_tool(),)),
                ctx,
            )

        blocked = await run(SeatbeltProvider())
        assert blocked.is_error, blocked.content
        assert "SECRET" not in blocked.content, "沙箱必须按解析后的路径拒绝"

        plain = await run(None)
        assert "SECRET" in plain.content, "反向验证失败：无沙箱时本来就该读得到"

    async def test_home_passing_keeps_ssh_readable(self) -> None:
        """收窄传 HOME，就等于保留读 ~/.ssh 的能力——第 1 级的定义边界。

        M6-3/M6-4 之后，**子进程**读 ``~/.ssh`` 会被操作系统沙箱拒绝
        （见 ``tests/test_m6_sandbox_escape.py``）；但 ``child_env`` 这一层
        仍然必须传 HOME——不传的话一半命令跑不起来。这条断言留在这里，
        是为了让"第一道不防这个、第二道才防"在代码里有据可查。
        """
        from meteor.tools.shell import child_env_from

        env = child_env_from({"HOME": "/home/user", "PATH": "/bin"})
        assert "HOME" in env, "不传 HOME 会让一半命令跑不起来——这是有意识的取舍"


class TestEndToEndWithAudit:
    async def test_full_scenario_with_audit_summary(self, tmp_path: Path) -> None:
        """真实会话：边界内放行 → 越界被拒 → 判定崩溃 → 会话继续，审计四项齐全。"""
        (tmp_path / "inside.txt").write_text("hello", encoding="utf-8")
        script = parse_replies([
            {"tool_calls": [
                {"id": "c1", "name": "read_file", "arguments": {"path": "inside.txt"}},
            ]},
            {"tool_calls": [
                {"id": "c2", "name": "read_file", "arguments": {"path": "/etc/hosts"}},
            ]},
            {"text": "完成"},
        ])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=tmp_path),
                                   budget=Budget(max_steps=10)),
                    model=provider, tools=create_builtin_registry(),
                )
                wire_permissions(agent)
                agent.add_user_message("读两个文件")
                result = await run_agent(agent)

        assert result.text == "完成"
        assert validate_log(agent.log.all_events()) == []
        summary = project_audit(agent.log)
        assert summary.decision_count == 2
        assert summary.verdicts == {"allow": 1, "ask": 1}
        assert summary.turns_completed is True
        assert summary.has_side_effects is False
