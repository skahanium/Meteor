"""M6-13 收尾审视补的东西（每条一个类，照 M5 的 `test_m5_review_fixes.py` 形态）。

M6 各步自查轮修的问题**已有回归测试**（散在 `test_m6_*.py` 里，路线图的复盘修复表逐条
指向它们）；本文件只装 **M6-13 收尾这一轮新发现**的：

1. `TestMcpServerLeakOnLoadFailure`——**真 bug**：`wire_mcp` 只在全部服务器走完才挂
   `agent.mcp`，某台服务器的工具注册抛错时已启动的服务器没人关（`async_main` 的
   `finally` 因 `agent.mcp is None` 变空操作），子进程是独立进程组 → 变孤儿。
   三格：直接调 `wire_mcp`、真实 `async_main` 的失败路径、真实 `async_main` 的正常退出。
2. `TestJsonModeKeepsStdoutPure`——**真 bug**：`--json` 模式下接线期的警告（MCP 连不上等）
   写进了 JSONL，一行 rich 文本就把事件流写坏；现在诊断一律走 stderr。
3. `TestReplForkSharesMcpRuntime`——REPL `/fork` 的 MCP 语义此前没写进代码：
   分叉分支**共享、不拥有**父分支的运行时，关一次就够。
4. `TestCreateAgentDoesNotStartMcp`——`create_agent`（同步内存入口）**有意**不接 MCP，
   钉住"这是有意的、不是漏接"。
5. `TestValidatorKeywordWhitelist`——`SUPPORTED_KEYWORDS` 里列了而校验器不读的关键字，
   等于告诉模型"这个约束有效"而实际不校验；用 AST 提取 `_validate_node` 真正读的关键字
   求差。
6. `TestGuardCountMatchesDocs`——`development.md` 的守卫条数与实际条数必须一致（漂过）。
7. `TestDeterminismGuard`——钩子/MCP 故障注入矩阵的**第 10 行**：确定性守卫（元测试）。
   守卫对象是**不导入 time/random/uuid/datetime 的干净模块**（`sandbox/policy.py`、
   `sandbox/seatbelt.py`、`permission/engine.py`）——`hooks/base.py` 与 `mcp/tools.py`
   必须 `import time`（超时计时），不能照抄 M5 那条"不许导入 time"。
8. `TestDegradedPathSkipDiscipline`——降级矩阵的**第 6 行**：降级路径用例永不 skip、
   需要真实 Seatbelt 的格子 skip 时必须写明原因（此前只是结构事实，无断言）。
"""

from __future__ import annotations

import ast
import io
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, cast

import pytest
from rich.console import Console

from meteor.agent import AgentHandle
from meteor.app.cli import async_main, create_agent
from meteor.app.mcp_wiring import close_mcp, wire_mcp
from meteor.app.permissions import wire_permissions
# 分叉的 MCP 语义只在 `_handle_fork` 里落地（公开入口 `run_repl` 的 /fork 走的就是它）；
# 这里直接测那个接缝，避免为了一次分叉去搭一整套 prompt session。
from meteor.app.repl import _handle_fork  # pyright: ignore[reportPrivateUsage]
from meteor.app.session_wiring import start_new_session
from meteor.config import Config, McpServerConfig
from meteor.mcp.tools import McpToolRegistrationError, namespaced_name
from meteor.permission import AccessRequest, PermissionEngine, RuleSet
from meteor.sandbox.policy import policy_for
from meteor.sandbox.seatbelt import render_profile
from meteor.tools import create_builtin_registry
from meteor.tools.validate import (
    ANNOTATION_KEYWORDS,
    SUPPORTED_KEYWORDS,
    VALIDATION_KEYWORDS,
    unsupported_keywords,
    validate_args,
)
from meteor.testing.fake_mcp import discover_result, tools_list_result, write_script
from meteor.types import AgentSpec, Boundary

#: 记录自己 pid 再 exec 成假 MCP 服务器的包装——这样 `StdioTransport` 起的那个进程
#: 就是它，`os.kill(pid, 0)` 能判断它是否还活着。
_PID_WRAPPER = (
    "import os, sys\n"
    "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
    "os.execv(sys.executable, [sys.executable, '-m', 'meteor.testing.fake_mcp', *sys.argv[2:]])\n"
)

_GOOD_TOOLS = [{"name": "echo", "description": "原样返回", "inputSchema": {"type": "object"}}]
#: 用了校验器不支持的关键字（`oneOf`）——注册时抛 `McpToolRegistrationError`。
_BAD_TOOLS = [
    {
        "name": "weird",
        "description": "用 oneOf 的工具",
        "inputSchema": {"type": "object", "oneOf": [{"required": ["a"]}]},
    }
]


def _server(
    tmp_path: Path,
    name: str,
    tools: list[dict[str, Any]],
) -> tuple[McpServerConfig, Path]:
    """一台假 MCP 服务器 + 它记录 pid 的文件。"""
    script_path = tmp_path / f"{name}-script.json"
    write_script(
        [{"result": discover_result()}, {"result": tools_list_result(tools)}], script_path
    )
    pidfile = tmp_path / f"{name}.pid"
    command = (
        sys.executable, "-c", _PID_WRAPPER, str(pidfile),
        "--script", str(script_path),
    )
    return McpServerConfig(name=name, command=command), pidfile


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_dead(pidfile: Path, timeout: float = 5.0) -> bool:
    """等那个进程真的消失（关闭是异步收尾，给它一点时间）。"""
    if not pidfile.exists():
        return True
    pid = int(pidfile.read_text(encoding="utf-8").strip())
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return False


def _agent(tmp_path: Path) -> AgentHandle:
    """一个最小句柄（工具表齐、模型占位——这些用例只跑装配，不调模型）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return AgentHandle(
        id="root",
        spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=workspace)),
        model=cast(Any, None),
        tools=create_builtin_registry(),
    )


# --------------------------------------------------------------------------- #
# 1. 装载期失败不留残留进程（真 bug 的回归）
# --------------------------------------------------------------------------- #


class TestMcpServerLeakOnLoadFailure:
    async def test_registration_failure_closes_already_started_servers(
        self, tmp_path: Path
    ) -> None:
        """第一台连上并注册成功、第二台注册失败 → **两台都必须被关掉**。"""
        good, good_pid = _server(tmp_path, "good", _GOOD_TOOLS)
        bad, bad_pid = _server(tmp_path, "bad", _BAD_TOOLS)
        agent = _agent(tmp_path)
        wire_permissions(agent, workspace=agent.spec.boundary.workspace)

        with pytest.raises(McpToolRegistrationError):
            await wire_mcp(agent, Config(mcp=(good, bad), workspace=tmp_path))

        assert agent.mcp is None, "失败后运行时不该留在句柄上"
        assert _wait_dead(good_pid), "已经启动成功的服务器没被关掉——泄漏"
        assert _wait_dead(bad_pid), "注册失败的那台自己也没被关掉——泄漏"

    async def test_cli_path_also_leaves_no_process_behind(self, tmp_path: Path) -> None:
        """走真实 ``async_main``：装载期失败 → 退出码 2，且两台服务器都不残留。"""
        good, good_pid = _server(tmp_path, "good", _GOOD_TOOLS)
        bad, bad_pid = _server(tmp_path, "bad", _BAD_TOOLS)
        config_path = tmp_path / "config.toml"
        config_path.write_text(_toml_for((good, bad)), encoding="utf-8")
        workspace = tmp_path / "ws"
        workspace.mkdir()

        out, err = io.StringIO(), io.StringIO()
        code = await async_main(
            [
                "-p", "任务", "--json",
                # MCP 接线在 API Key 检查之后，所以得先过那一关；这里根本不会真的调模型
                # （`wire_mcp` 抛错就返回 2 了）。
                "--api-key", "test-key",
                "--workspace", str(workspace),
                "--state-dir", str(tmp_path / "state"),
                "--config", str(config_path),
            ],
            stdout=out, stderr=err,
        )
        assert code == 2
        assert "MCP 工具注册错误" in err.getvalue()
        assert _wait_dead(good_pid)
        assert _wait_dead(bad_pid)

    async def test_happy_path_closes_the_server_on_exit(self, tmp_path: Path) -> None:
        good, good_pid = _server(tmp_path, "good", _GOOD_TOOLS)
        config_path = tmp_path / "config.toml"
        config_path.write_text(_toml_for((good,)), encoding="utf-8")
        workspace = tmp_path / "ws"
        workspace.mkdir()

        from meteor.testing.fake_model import FakeModel
        from meteor.testing.script import parse_replies

        with FakeModel(parse_replies([{"text": "好"}])) as fake:
            out = io.StringIO()
            code = await async_main(
                [
                    "-p", "任务", "--json",
                    "--base-url", fake.base_url,
                    "--workspace", str(workspace),
                    "--state-dir", str(tmp_path / "state"),
                    "--config", str(config_path),
                ],
                stdout=out,
            )
        assert code == 0
        assert _wait_dead(good_pid), "正常退出也要关掉服务器"


def _toml_for(servers: tuple[McpServerConfig, ...]) -> str:
    lines: list[str] = []
    for server in servers:
        lines.append("[[mcp]]")
        lines.append(f'name = "{server.name}"')
        lines.append(f"command = {_toml_array(server.command)}")
        lines.append("")
    return "\n".join(lines)


def _toml_array(items: tuple[str, ...]) -> str:
    import json

    return json.dumps(list(items))


# --------------------------------------------------------------------------- #
# 2. REPL /fork 的 MCP 语义：共享、不拥有
# --------------------------------------------------------------------------- #


class TestJsonModeKeepsStdoutPure:
    async def test_wiring_warnings_go_to_stderr_not_the_event_stream(
        self, tmp_path: Path
    ) -> None:
        """`--json` 的 stdout 只能有 JSONL：接线期警告（MCP 连不上等）必须走 stderr。

        一行 rich 文本混进事件流，脚本消费者就会解析失败——M6-13 修的第二个真问题。
        """
        broken = McpServerConfig(
            name="broken", command=(sys.executable, "-c", "import sys; sys.exit(3)")
        )
        config_path = tmp_path / "config.toml"
        config_path.write_text(_toml_for((broken,)), encoding="utf-8")
        workspace = tmp_path / "ws"
        workspace.mkdir()

        from meteor.testing.fake_model import FakeModel
        from meteor.testing.script import parse_replies

        with FakeModel(parse_replies([{"text": "好"}])) as fake:
            out, err = io.StringIO(), io.StringIO()
            code = await async_main(
                [
                    "-p", "任务", "--json",
                    "--base-url", fake.base_url,
                    "--workspace", str(workspace),
                    "--state-dir", str(tmp_path / "state"),
                    "--config", str(config_path),
                ],
                stdout=out, stderr=err,
            )
        assert code == 0, "MCP 连不上不是致命错误"
        lines = [line for line in out.getvalue().splitlines() if line.strip()]
        assert lines, "事件流不该是空的"
        for line in lines:
            json.loads(line)  # 每一行都必须是合法 JSON——否则这条测试就在抓真问题
        assert "broken" in err.getvalue(), "连接失败的警告要出现在 stderr"


class TestReplForkSharesMcpRuntime:
    async def test_fork_shares_the_runtime_and_closes_once(self, tmp_path: Path) -> None:
        good, good_pid = _server(tmp_path, "good", _GOOD_TOOLS)
        workspace = tmp_path / "ws"
        workspace.mkdir()
        startup = start_new_session(
            model="m",
            workspace=workspace,
            provider=cast(Any, None),
            tools=create_builtin_registry(),
            state_dir=tmp_path / "state",
        )
        agent = startup.agent
        try:
            wire_permissions(agent, workspace=workspace)
            runtime = await wire_mcp(agent, Config(mcp=(good,), workspace=workspace))
            agent.add_user_message("第一轮")

            forked = _handle_fork(
                agent, startup.info, "/fork 1", Console(file=io.StringIO()), tmp_path / "state"
            )
            assert forked is not None
            assert forked.agent.mcp is agent.mcp, "分叉分支共享父分支的运行时（不重新启动）"
            assert namespaced_name("good", "echo") in forked.agent.tools.names()

            await close_mcp(agent)  # 关一次就够
            assert runtime.clients == ()
            assert agent.mcp is None
            assert _wait_dead(good_pid), "关一次之后服务器应该已经退出"
        finally:
            startup.close()


# --------------------------------------------------------------------------- #
# 3. create_agent 有意不接 MCP
# --------------------------------------------------------------------------- #


class TestCreateAgentDoesNotStartMcp:
    def test_configured_servers_are_not_started_by_the_sync_entry(self, tmp_path: Path) -> None:
        good, good_pid = _server(tmp_path, "good", _GOOD_TOOLS)
        agent = create_agent(Config(mcp=(good,), workspace=tmp_path), cast(Any, None))

        assert agent.mcp is None, "同步入口不启动 MCP（wire_mcp 是异步的）"
        assert not any(name.startswith("mcp__") for name in agent.tools.names())
        assert not good_pid.exists(), "服务器进程压根不该被启动"


# --------------------------------------------------------------------------- #
# 4. 校验器关键字白名单与实现一致
# --------------------------------------------------------------------------- #


def _keys_read_by_validator() -> set[str]:
    """用 AST 提取 ``_validate_node`` 真正从 schema 里读的关键字。"""
    source = Path("src/meteor/tools/validate.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    func = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_validate_node"
    )
    keys: set[str] = set()
    for node in ast.walk(func):
        # schema.get("xxx", ...)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "schema"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            keys.add(node.args[0].value)
        # schema["xxx"]
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == "schema"
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
        ):
            keys.add(node.slice.value)
        # "xxx" in schema
        if (
            isinstance(node, ast.Compare)
            and isinstance(node.left, ast.Constant)
            and isinstance(node.left.value, str)
            and any(isinstance(op, ast.In) for op in node.ops)
        ):
            keys.add(node.left.value)
    return keys


class TestValidatorKeywordWhitelist:
    def test_whitelist_matches_what_the_validator_actually_reads(self) -> None:
        """白名单里列了而校验器不读 = 告诉模型"这个约束有效"而实际不校验。"""
        assert _keys_read_by_validator() == set(VALIDATION_KEYWORDS), (
            "SUPPORTED_KEYWORDS 的校验部分与 _validate_node 实际读的关键字对不上——"
            "新增/删除关键字时两边都要改"
        )

    def test_supported_is_validation_plus_annotations(self) -> None:
        assert SUPPORTED_KEYWORDS == VALIDATION_KEYWORDS | ANNOTATION_KEYWORDS
        assert not (VALIDATION_KEYWORDS & ANNOTATION_KEYWORDS)

    def test_annotation_keywords_do_not_affect_validation(self) -> None:
        """注解关键字出现在 schema 里既不被报"不支持"，也不改变校验结果。"""
        schema = {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "给人看的"}},
            "required": ["path"],
        }
        assert unsupported_keywords(schema) == []
        assert validate_args({"path": "a.py"}, schema) == []
        assert validate_args({}, schema) != []


# --------------------------------------------------------------------------- #
# 5. 架构守卫条数与文档一致
# --------------------------------------------------------------------------- #


class TestGuardCountMatchesDocs:
    def test_development_guide_states_the_real_count(self) -> None:
        guide = Path("docs/30-guide/development.md").read_text(encoding="utf-8")
        match = re.search(r"它目前有 \*\*(\d+) 条\*\*", guide)
        assert match is not None, "development.md 里找不到『它目前有 **N 条**』"
        documented = int(match.group(1))
        actual = sum(
            1
            for node in ast.walk(
                ast.parse(Path("tests/test_architecture_guard.py").read_text(encoding="utf-8"))
            )
            if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
        )
        assert documented == actual, (
            f"development.md 写 {documented} 条，tests/test_architecture_guard.py 实际 {actual} 条——"
            "加守卫规则时两边都要改"
        )


# --------------------------------------------------------------------------- #
# 6. 钩子/MCP 故障注入矩阵第 10 行：确定性守卫（元测试）
# --------------------------------------------------------------------------- #

#: 决策**不许**依赖的东西（M4 租金、M5 预算同款纪律）。
_FORBIDDEN_DETERMINISM_IMPORTS = frozenset({"time", "random", "uuid", "datetime", "secrets"})

#: 被守卫的干净模块：它们做的是"给定输入 → 给定结论"的纯决策。
#: **不包含** `hooks/base.py` 与 `mcp/tools.py`——它们必须 `import time`（超时计时）。
_GUARDED_MODULES = (
    "src/meteor/sandbox/policy.py",
    "src/meteor/sandbox/seatbelt.py",
    "src/meteor/permission/engine.py",
)


def _determinism_violations(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in _FORBIDDEN_DETERMINISM_IMPORTS:
                    found.append(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module.split(".")[0] in _FORBIDDEN_DETERMINISM_IMPORTS:
                found.append(node.module)
    return found


class TestDeterminismGuard:
    @pytest.mark.parametrize("relative", _GUARDED_MODULES)
    def test_decision_modules_do_not_depend_on_time_or_randomness(self, relative: str) -> None:
        violations = _determinism_violations(Path(relative))
        assert violations == [], (
            f"{relative} 导入了 {violations}——决策一旦依赖时间或随机数，"
            "恢复 / 分叉后行为就不一致（投影确定性的同源纪律）"
        )

    def test_injecting_a_time_dependency_turns_the_guard_red(self, tmp_path: Path) -> None:
        """元测试：守卫本身没坏——往被守卫的文件里插一行 `import time` 必须被报出来。"""
        target = tmp_path / "policy.py"
        target.write_text(
            "from __future__ import annotations\nimport time\n", encoding="utf-8"
        )
        assert _determinism_violations(target) == ["time"]

    def test_same_input_decides_the_same_way_three_times(self) -> None:
        """同一判定输入重放三次，结论逐字段相同（不靠 sleep、不看时钟）。"""
        engine = PermissionEngine(
            boundary=Boundary(workspace=Path("/tmp/m6-determinism")),
            rules=RuleSet(),
        )
        request = AccessRequest("bash", "exec", paths=("/etc/hosts",), opaque=True)
        decisions = [engine.decide(request) for _ in range(3)]
        assert decisions[0] == decisions[1] == decisions[2]

    def test_same_policy_renders_the_same_profile_three_times(self) -> None:
        policy = policy_for(Boundary(workspace=Path("/tmp/m6-determinism")))
        profiles = [render_profile(policy) for _ in range(3)]
        assert profiles[0] == profiles[1] == profiles[2]


# --------------------------------------------------------------------------- #
# 7. 降级矩阵第 6 行：降级路径永不 skip、需要真实沙箱的格子写明原因
# --------------------------------------------------------------------------- #


def _escape_module_tree() -> ast.Module:
    return ast.parse(
        Path("tests/test_m6_sandbox_escape.py").read_text(encoding="utf-8")
    )


def _decorator_names(node: ast.ClassDef | ast.FunctionDef) -> set[str]:
    names: set[str] = set()
    for decorator in node.decorator_list:
        if isinstance(decorator, ast.Name):
            names.add(decorator.id)
        elif isinstance(decorator, ast.Attribute):
            names.add(decorator.attr)
    return names


class TestDegradedPathSkipDiscipline:
    def test_degraded_path_class_carries_no_seatbelt_marker(self) -> None:
        """降级路径的用例**永不 skip**——它们注入平台标识，任何机器都能跑。"""
        tree = _escape_module_tree()
        degraded = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef) and node.name == "TestDegradedPathNeverSkips"
        )
        assert "requires_seatbelt" not in _decorator_names(degraded)

    def test_every_seatbelt_marker_is_a_skipif_with_a_readable_reason(self) -> None:
        """需要真实 Seatbelt 的格子可以 skip，但必须写明原因（不是静默消失）。"""
        source = Path("tests/test_m6_sandbox_escape.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        marker = next(
            node
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "requires_seatbelt"
                for target in node.targets
            )
        )
        assert isinstance(marker.value, ast.Call)
        assert isinstance(marker.value.func, ast.Attribute)
        assert marker.value.func.attr == "skipif", "marker 必须是 skipif（条件 + 原因）"
        keywords = {kw.arg for kw in marker.value.keywords}
        assert "reason" in keywords, "skipif 必须带 reason——降级时用户要知道为什么没跑"
        assert "Seatbelt" in source.split("requires_seatbelt = ", 1)[1][:400], (
            "reason 里要写清是 Seatbelt 不可用"
        )

    def test_the_marker_is_used_somewhere(self) -> None:
        tree = _escape_module_tree()
        used = [
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.ClassDef, ast.FunctionDef))
            and "requires_seatbelt" in _decorator_names(node)
        ]
        assert used, "没有任何用例挂 requires_seatbelt——marker 与降级纪律脱节"
