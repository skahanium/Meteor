"""全仓库架构分层与解耦守卫测试（对照 docs/20-design/architecture.svg 与 decoupling.md）。"""

from __future__ import annotations

import ast
from pathlib import Path


def _imports_in_file(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def test_dependency_direction_matches_architecture_layers() -> None:
    """调用只向下：检查每一层绝不反向依赖上层或越权依赖无关兄弟层。"""
    rules: dict[str, tuple[str, ...]] = {
        "src/meteor/types.py": ("meteor.",),
        "src/meteor/cancel.py": ("meteor.",),
        "src/meteor/session.py": (
            "meteor.agent",
            "meteor.model",
            "meteor.tools",
            "meteor.context",
            "meteor.app",
        ),
        "src/meteor/model": ("meteor.agent", "meteor.tools", "meteor.context", "meteor.app"),
        "src/meteor/tools": ("meteor.agent", "meteor.model", "meteor.context", "meteor.app"),
        "src/meteor/context": ("meteor.agent", "meteor.model", "meteor.tools", "meteor.app"),
        "src/meteor/agent": ("meteor.app", "meteor.testing"),
    }
    for target, forbidden in rules.items():
        path = Path(target)
        files = [path] if path.is_file() else sorted(path.glob("*.py"))
        for file_path in files:
            for mod in _imports_in_file(file_path):
                for bad in forbidden:
                    assert not (mod == bad.rstrip(".") or mod.startswith(bad)), (
                        f"架构分层违规：{file_path} 不应导入 {mod}"
                    )


def test_only_model_layer_and_testing_import_httpx() -> None:
    """原则 5（所有外部通信走一个门）：业务代码中只有 model/ 允许导入 httpx。"""
    for file_path in sorted(Path("src/meteor").rglob("*.py")):
        rel = file_path.relative_to("src/meteor").as_posix()
        if rel.startswith("model/") or rel.startswith("testing/"):
            continue
        imports = _imports_in_file(file_path)
        assert not any(m == "httpx" or m.startswith("httpx.") for m in imports), (
            f"违反原则 5：{file_path} 不允许直接导入 httpx"
        )


def _frontend_renderer_files() -> list[str]:
    """受两条前端守卫约束的文件：JSON 渲染器、``-p`` 单次模式的流式渲染器，以及 **TUI 的全部文件**。

    ``app/tui/`` 按 glob 整目录纳入（M7-10 / D14）——只枚举几个文件名的守卫对新增目录形同虚设。
    M7-12 起 REPL 已退役，它的渲染器搬到 ``stream_render.py``（仍受守卫约束）。
    """
    files = ["src/meteor/app/json_mode.py", "src/meteor/app/stream_render.py"]
    files.extend(
        str(path) for path in sorted(Path("src/meteor/app/tui").rglob("*.py"))
    )
    return files


def test_app_renderers_do_not_access_private_agent_internals() -> None:
    """ADR-0011：前端渲染器（json_mode / stream_render / tui）不得触碰核心循环私有函数或日志内部结构。"""
    for rel in _frontend_renderer_files():
        source = Path(rel).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert node.attr not in ("_events", "_stream_reply", "_execute_tool_batch"), (
                    f"{rel} 违规访问了核心私有属性 {node.attr}"
                )

def test_recovery_validation_stays_in_log_layer() -> None:
    """M2-4：日志校验必须留在 context/ 层，恢复重建句柄才放在 agent/ 层。

    ``context/recovery.py`` 若导入 ``agent/``，日志层就反向依赖了循环层——
    分层纪律失效，而校验本是纯函数，本不需要任何运行期协作对象。
    """
    imports = _imports_in_file(Path("src/meteor/context/recovery.py"))
    forbidden = ("meteor.agent", "meteor.model", "meteor.tools", "meteor.app")
    for mod in imports:
        for bad in forbidden:
            assert not (mod == bad.rstrip(".") or mod.startswith(bad)), (
                f"架构分层违规：context/recovery.py 不应导入 {mod}"
            )


def test_restore_module_does_not_touch_frontends() -> None:
    """恢复是核心能力：``agent/recovery.py`` 不依赖任何前端（app/）。"""
    imports = _imports_in_file(Path("src/meteor/agent/recovery.py"))
    assert not any(mod == "meteor.app" or mod.startswith("meteor.app") for mod in imports), (
        f"架构分层违规：agent/recovery.py 不应导入前端：{sorted(imports)}"
    )

def test_fork_layers_respect_architecture_boundaries() -> None:
    """M2-5：只读视图留在 context/ 层，复制分叉在 agent/ 层，两者都不依赖前端。"""
    ctx_imports = _imports_in_file(Path("src/meteor/context/fork.py"))
    for mod in ctx_imports:
        for bad in ("meteor.agent", "meteor.model", "meteor.tools", "meteor.app"):
            assert not (mod == bad or mod.startswith(bad + ".")), (
                f"架构分层违规：context/fork.py 不应导入 {mod}"
            )

    agent_imports = _imports_in_file(Path("src/meteor/agent/fork.py"))
    assert not any(mod == "meteor.app" or mod.startswith("meteor.app.") for mod in agent_imports), (
        f"架构分层违规：agent/fork.py 不应导入前端：{sorted(agent_imports)}"
    )


def test_app_renderers_do_not_import_file_session_log_directly() -> None:
    """M2-6：前端渲染器（含 ``app/tui/``）只调公开会话接线 API，不直接碰 FileSessionLog。"""
    for rel in _frontend_renderer_files():
        source = Path(rel).read_text(encoding="utf-8")
        assert "FileSessionLog" not in source, f"{rel} 不应直接引用 FileSessionLog"


def test_permission_layer_only_depends_on_types() -> None:
    """M3-2：判定是纯函数，``permission/`` 只认 ``types.py``。

    它若导入 ``tools`` / ``agent`` / ``app`` / ``model`` / ``context``，
    "安全在管道里"就变成了"权限层知道所有工具怎么实现"——
    判定器必须谁都不认识，才能被单独测试、单独替换。
    """
    allowed = ("meteor.types", "meteor.cancel")
    for file_path in sorted(Path("src/meteor/permission").glob("*.py")):
        for mod in _imports_in_file(file_path):
            if not (mod == "meteor" or mod.startswith("meteor.")):
                continue
            # 包内引用（__init__.py 导出自己的子模块）是正常的，不算跨层依赖。
            if mod == "meteor.permission" or mod.startswith("meteor.permission."):
                continue
            assert any(mod == ok or mod.startswith(ok + ".") for ok in allowed), (
                f"架构分层违规：{file_path} 只应依赖 types.py / cancel.py，却导入了 {mod}"
            )


def test_context_layer_does_not_depend_on_permission() -> None:
    """M3-2：审计视图只读日志与 ``types.py``，不该知道权限规则怎么写（ADR-0018 决定五）。"""
    for file_path in sorted(Path("src/meteor/context").glob("*.py")):
        for mod in _imports_in_file(file_path):
            assert not (mod == "meteor.permission" or mod.startswith("meteor.permission.")), (
                f"架构分层违规：{file_path} 不应导入 permission——改规则不该牵动日志层"
            )


def test_context_layer_does_not_depend_on_tools() -> None:
    """M4：标记与清扫靠结构化原语的 ``metadata["path"]``，但**通过事件**拿，不直接依赖。

    ``context/`` 一旦导入 ``tools/``，日志层就知道了工具怎么实现——
    换一套原语、改一个工具名都要牵动标记器与活锁检测。
    反向（tools → context）同样不允许：工具只声明事实，记账走 ``ToolContext.record``。
    """
    for file_path in sorted(Path("src/meteor/context").glob("*.py")):
        for mod in _imports_in_file(file_path):
            assert not (mod == "meteor.tools" or mod.startswith("meteor.tools.")), (
                f"架构分层违规：{file_path} 不应导入 tools——路径要从事件里读"
            )
    for file_path in sorted(Path("src/meteor/tools").glob("*.py")):
        for mod in _imports_in_file(file_path):
            assert not (mod == "meteor.context" or mod.startswith("meteor.context.")), (
                f"架构分层违规：{file_path} 不应导入 context——记账走 ToolContext.record"
            )


def test_compaction_lives_in_the_assembler_not_the_loop() -> None:
    """原则 1：压缩决策在装配器里，循环只调 ``assemble()``。

    ``loop.py`` 里出现租金、清扫、活锁或标记就是在循环里做压缩决策——
    那正是 M4 计划"明确不做"的第一条。
    """
    source = Path("src/meteor/agent/loop.py").read_text(encoding="utf-8")
    for forbidden in (
        "sweep",
        "project_rent",
        "mark_context",
        "livelock",
        "CompactionSummaryEvent",
        "CompactionPausedEvent",
        "ContextMarkedEvent",
    ):
        assert forbidden not in source, f"loop.py 不应出现压缩逻辑：{forbidden}"


def test_tools_layer_uses_permission_but_not_the_reverse() -> None:
    """解耦地图 #4：管道依赖权限模块（这是明确允许的耦合），反向不允许。"""
    pipeline = Path("src/meteor/tools/pipeline.py")
    imports = _imports_in_file(pipeline)
    assert any(mod == "meteor.permission" or mod.startswith("meteor.permission.") for mod in imports), (
        "管道应当导入 permission——安全在管道里"
    )


def test_terminal_approver_lives_in_app_not_permission() -> None:
    """M3-4：终端审批必须放在 ``app/``——``permission/`` 只定义协议，不认识终端。

    放错层的后果：权限层反向依赖前端，判定就无法被单独测试、单独替换。
    """
    assert Path("src/meteor/app/approver.py").exists(), "TerminalApprover 应在 app/approver.py"
    assert not Path("src/meteor/permission/terminal.py").exists()
    for file_path in sorted(Path("src/meteor/permission").glob("*.py")):
        for mod in _imports_in_file(file_path):
            assert not (mod == "meteor.app" or mod.startswith("meteor.app.")), (
                f"架构分层违规：{file_path} 不应导入前端 {mod}"
            )
            assert mod != "rich" and not mod.startswith("rich."), (
                f"架构分层违规：{file_path} 不应导入终端渲染库 rich"
            )


def test_approval_protocol_has_second_implementation() -> None:
    """解耦地图 #7：审批接缝值得存在，是因为已经有第二个实现（终端 vs 无人值守）。

    M7-11 起是第三个：队列式审批器（TUI 用，等回答时界面不卡住）也满足同一协议。
    """
    from meteor.app.approver import TerminalApprover
    from meteor.app.tui.approver import QueueApprover
    from meteor.permission.approval import Approver, DenyAllApprover

    assert isinstance(DenyAllApprover(), Approver)
    assert isinstance(TerminalApprover(console=None), Approver)
    assert isinstance(QueueApprover(), Approver)


def _meteor_imports(path: Path) -> set[str]:
    """一个文件导入的全部 ``meteor.*`` 模块名（用于"只依赖某某"的白名单守卫）。"""
    found: set[str] = set()
    for mod in _imports_in_file(path):
        if mod == "meteor" or mod.startswith("meteor."):
            found.add(mod)
    return found


def test_snapshot_store_has_no_meteor_dependencies() -> None:
    """M5-9：写前快照存储是纯存储——不认识事件、日志、权限或智能体。

    它一旦导入 ``context/`` 或 ``agent/``，"快照在宪法层、只是 harness 的存储"
    就会变成循环依赖；保持零内部依赖也让它可以被单独测试、单独替换。
    """
    assert _meteor_imports(Path("src/meteor/tools/snapshot.py")) == set()


def test_credentials_store_has_no_meteor_dependencies() -> None:
    """ADR-0027：API Key 与配置档案存储是纯存储——只标准库 + 惰性 keyring。

    它被 ``config.py``、``app/keys_cli.py``、``app/tui/`` 与 ``app/permissions.py``
    共用；一旦导入任何 ``meteor.*``（哪怕只是 ``types``）就会在配置层与权限层之间
    制造循环或把"密钥存储"和"谁能用密钥"绑在一起。
    """
    assert _meteor_imports(Path("src/meteor/credentials.py")) == set()


def test_undo_only_depends_on_types_and_snapshot_store() -> None:
    """M5-10：撤销规划/还原只依赖词汇表与快照存储。

    ``agent/undo.py`` 若导入 ``context/``（为了读日志）或 ``permission/``，
    "undo 是 harness 行为、只看日志内容"的边界就被打破；读源日志的只读入口
    由调用方（``AgentHandle.undo`` / ``session_wiring.undo_session``）提供。
    """
    assert _meteor_imports(Path("src/meteor/agent/undo.py")) <= {
        "meteor.types",
        "meteor.tools.snapshot",
    }


def test_budget_ledger_only_depends_on_types() -> None:
    """M5-5：预算账本是纯函数——只依赖 ``types.py``，不导入 context / tools / model / app。"""
    assert _meteor_imports(Path("src/meteor/agent/budget.py")) == {"meteor.types"}


def test_model_wrappers_do_not_import_agent_or_context() -> None:
    """M5-3/M5-4：重试与降级包装只通过回调上报，``model/`` 不认识句柄与日志。

    记账由 ``app/model_wiring.py`` 把回调绑定到句柄；包装器一旦直接导入
    ``agent/`` 或 ``context/``，就不能被别的循环复用。
    """
    for rel in ("src/meteor/model/retry.py", "src/meteor/model/fallback.py"):
        imports = _meteor_imports(Path(rel))
        assert all(
            mod == "meteor.cancel"
            or mod == "meteor.types"
            or mod.startswith("meteor.model")
            for mod in imports
        ), f"{rel} 导入了约定之外的内部模块：{sorted(imports)}"


def test_sandbox_layer_only_depends_on_types_cancel_and_permission() -> None:
    """M6-2：``sandbox/`` 只依赖词汇表、取消令牌与判定层。

    它若导入 ``tools`` / ``agent`` / ``model`` / ``context`` / ``app``，
    "沙箱只是把 argv 包起来"就变成了"沙箱知道工具怎么实现、循环怎么跑"——
    而 ``tools/`` 反过来要导入 ``sandbox/``（bash 接线），双向依赖会成环。
    ``permission/`` 本身只依赖 ``types``，所以方向仍然向下。
    """
    allowed = ("meteor.types", "meteor.cancel", "meteor.permission")
    for file_path in sorted(Path("src/meteor/sandbox").glob("*.py")):
        for mod in _meteor_imports(file_path):
            if mod == "meteor.sandbox" or mod.startswith("meteor.sandbox."):
                continue  # 包内引用是正常的
            assert any(mod == ok or mod.startswith(ok + ".") for ok in allowed), (
                f"架构分层违规：{file_path} 只应依赖 types / cancel / permission，"
                f"却导入了 {mod}"
            )


def test_hooks_layer_only_depends_on_types_and_cancel() -> None:
    """M6-6：``hooks/`` 只依赖词汇表与取消令牌——与 ``permission/`` 同款位置。

    它同时被 ``agent/`` 与 ``tools/`` 依赖，而 ``tools/`` 不能依赖 ``agent/``（守卫）。
    契约一旦导入 ``agent`` / ``tools`` / ``permission`` / ``app``，要么成环、要么让
    "钩子只是额外的否决权"变成"钩子知道所有工具与循环怎么实现"。
    """
    allowed = ("meteor.types", "meteor.cancel")
    for file_path in sorted(Path("src/meteor/hooks").glob("*.py")):
        for mod in _meteor_imports(file_path):
            if mod == "meteor.hooks" or mod.startswith("meteor.hooks."):
                continue  # 包内引用是正常的
            assert any(mod == ok or mod.startswith(ok + ".") for ok in allowed), (
                f"架构分层违规：{file_path} 只应依赖 types / cancel，却导入了 {mod}"
            )


def test_pipeline_fires_hooks_at_the_permission_point() -> None:
    """M6-6：接入必须真的存在——``tools/pipeline.py`` 要在判定之后、执行之前触发钩子。

    与 ``test_tools_layer_uses_permission_but_not_the_reverse`` 同款：
    守的是"产品路径接上了"，不只是 ``HookRegistry`` 自己的单测绿。
    """
    source = Path("src/meteor/tools/pipeline.py").read_text(encoding="utf-8")
    imports = _imports_in_file(Path("src/meteor/tools/pipeline.py"))
    assert any(mod == "meteor.hooks.base" or mod.startswith("meteor.hooks.") for mod in imports), (
        "管道应当导入 hooks——闸门型钩子在判定之后、执行之前"
    )
    assert 'point="permission"' in source, "管道里必须有 permission 钩子点"


def test_loop_fires_hooks_at_two_points_and_stays_small() -> None:
    """M6-6：循环只多两个钩子点（``before_request`` / ``after_turn``）。

    行数红线由 ``tests/test_agent_loop.py::test_loop_file_stays_within_300_lines`` 守
    （那一条还额外要求 ``< 291``）；这里只守"接了哪两个点、第三个点不在循环里"。
    """
    source = Path("src/meteor/agent/loop.py").read_text(encoding="utf-8")
    assert 'point="before_request"' in source
    assert 'point="after_turn"' in source
    assert 'point="permission"' not in source, "permission 点在管道里，不在循环里"


def test_sandbox_layer_does_not_import_httpx() -> None:
    """M6-2：``sandbox/`` 不碰网络——第 2 级是本地进程限制，不是远程服务。

    原则 5（所有外部通信走一个门）现在只允许 ``model/`` 与 ``testing/`` 导入
    ``httpx``；沙箱包装 argv、读本地可执行文件，与网络无关。
    """
    for file_path in sorted(Path("src/meteor/sandbox").glob("*.py")):
        imports = _imports_in_file(file_path)
        assert not any(m == "httpx" or m.startswith("httpx.") for m in imports), (
            f"违反原则 5：{file_path} 不允许导入 httpx"
        )


def test_hooks_never_shell_out() -> None:
    """M6-7（D7）：钩子一律在 harness 进程内跑——装载与触发都不得起子进程。

    ``boundary.md`` 记着实测：4 个用**子进程**跑判定钩子的生产 harness 在钩子崩溃后
    **60/60 全部放行**，进程内的全部拒绝。所以配置里不接受命令入口，装载与触发代码
    也不许出现 ``subprocess``——这条守卫守的是"不做子进程钩子"这句话本身。
    """
    for target in (Path("src/meteor/hooks"), Path("src/meteor/app/hooks_wiring.py")):
        files = [target] if target.is_file() else sorted(target.glob("*.py"))
        for file_path in files:
            imports = _imports_in_file(file_path)
            assert not any(m == "subprocess" or m.startswith("subprocess.") for m in imports), (
                f"违反 D7：{file_path} 不允许导入 subprocess（钩子不做子进程）"
            )


def test_skills_layer_only_depends_on_path_normalization() -> None:
    """M6-8：``skills/`` 是数据装载层——只认识路径规范化，不认识工具、循环与前端。

    技能是**说明书数据**，装载逻辑一旦导入 ``tools`` / ``agent`` / ``app``，
    "技能只是数据"这句话就不成立了（数据层开始知道工具怎么跑、循环怎么转）。
    """
    allowed = ("meteor.permission.paths",)
    for file_path in sorted(Path("src/meteor/skills").glob("*.py")):
        for mod in _meteor_imports(file_path):
            if mod == "meteor.skills" or mod.startswith("meteor.skills."):
                continue  # 包内引用是正常的
            assert any(mod == ok or mod.startswith(ok + ".") for ok in allowed), (
                f"架构分层违规：{file_path} 只应依赖 permission.paths，却导入了 {mod}"
            )


def test_mcp_layer_only_depends_on_allowed_layers() -> None:
    """M6-11：``mcp/`` 只依赖 types / cancel / permission / sandbox / tools。

    它不认识循环（``agent``）、前端（``app``）与会话日志（``context``）——
    "MCP 只是又一个工具来源"，不该反过来知道谁在用它。
    """
    allowed = (
        "meteor.types", "meteor.cancel", "meteor.permission", "meteor.sandbox", "meteor.tools",
    )
    for file_path in sorted(Path("src/meteor/mcp").glob("*.py")):
        for mod in _meteor_imports(file_path):
            if mod == "meteor.mcp" or mod.startswith("meteor.mcp."):
                continue  # 包内引用是正常的
            if mod == "meteor":
                continue  # 只用来取 __version__（客户端 clientInfo）
            assert any(mod == ok or mod.startswith(ok + ".") for ok in allowed), (
                f"架构分层违规：{file_path} 只应依赖 types / cancel / permission / sandbox / tools，"
                f"却导入了 {mod}"
            )


def test_mcp_layer_does_not_import_httpx() -> None:
    """M6-11：``mcp/`` 只做 stdio——不碰网络，原则 5 的门不用动。"""
    for file_path in sorted(Path("src/meteor/mcp").glob("*.py")):
        imports = _imports_in_file(file_path)
        assert not any(m == "httpx" or m.startswith("httpx.") for m in imports), (
            f"违反原则 5 / Q14：{file_path} 不允许导入 httpx（M6 只做 stdio）"
        )


def test_tools_layer_does_not_depend_on_mcp() -> None:
    """M6-12：适配代码在 ``mcp/`` 里——``tools/`` 不认识 MCP。

    MCP 工具走的就是普通的 ``tools.Tool`` + ``execute_tool_call``；一旦 ``tools/`` 导入
    ``mcp/``，管道里就可能长出"如果是 MCP 工具就……"的特殊分支（验收要的"零特殊分支"）。
    """
    for file_path in sorted(Path("src/meteor/tools").glob("*.py")):
        for mod in _meteor_imports(file_path):
            assert not (mod == "meteor.mcp" or mod.startswith("meteor.mcp.")), (
                f"架构分层违规：{file_path} 不应导入 {mod}（适配在 mcp/，接线在 app/）"
            )


def test_delegate_and_steering_stay_in_agent_layer_and_use_the_right_seams() -> None:
    """M7-5 / M7-6：``delegate`` 与 ``steering`` 都在 ``agent/``，且不许绕过继承/装配器接缝。

    * ``agent/{delegate,steering,inheritance}.py`` 不依赖前端（``app/``）或测试基座
      （``testing/``）——``agent/`` 层的通用方向规则之外，明确认这三个 M7 新文件；
    * ``delegate`` 必须走 ``spawn_inherited_child``（边界 = 父 ∩ 子、预算不更宽、判定器
      从父引擎派生）——直接用 ``spawn_child`` 就绕过了 M7-4 的收窄器；
    * ``steering`` 不自己算压缩（压缩决策留在 ``CompactingAssembler``，原则 1）；
      循环只调一次 ``drain_steering(agent)``。
    """
    for rel in (
        "src/meteor/agent/delegate.py",
        "src/meteor/agent/steering.py",
        "src/meteor/agent/inheritance.py",
    ):
        imports = _meteor_imports(Path(rel))
        for mod in imports:
            assert not (mod == "meteor.app" or mod.startswith("meteor.app.")), (
                f"架构分层违规：{rel} 不应导入前端 {mod}"
            )
            assert not (mod == "meteor.testing" or mod.startswith("meteor.testing.")), (
                f"架构分层违规：{rel} 不应导入测试基座 {mod}"
            )

    delegate_source = Path("src/meteor/agent/delegate.py").read_text(encoding="utf-8")
    assert "spawn_inherited_child" in delegate_source
    assert "spawn_child(" not in delegate_source, (
        "delegate 必须走 spawn_inherited_child（收窄器 + 判定器派生），不能直接 spawn_child"
    )

    steering_source = Path("src/meteor/agent/steering.py").read_text(encoding="utf-8")
    for forbidden in (
        "mark_context",
        "sweep_context",
        "check_livelock",
        "CompactionSummaryEvent",
        "CompactionPausedEvent",
        "ContextMarkedEvent",
    ):
        assert forbidden not in steering_source, (
            f"agent/steering.py 不应自己算压缩逻辑：{forbidden}（留给 CompactingAssembler）"
        )


def test_private_write_isolation_never_lives_in_prompt_or_escapes_the_workspace() -> None:
    """M7-7：默认档写隔离靠判定 + 沙箱执行，不是写进系统提示的约定。

    * 私有目录模块 ``agent/private_dirs.py`` 不依赖前端 / 测试基座（``agent/`` 的通用方向规则）；
    * 私有目录创建在工作区内 ``.meteor/agents/``，但不是宪法层——它由判定器
      ``write_root`` 收窄写范围、由沙箱策略把可写根收成私有目录，**两处都得真的读
      ``boundary.write_root``**（只写在系统提示里等于没有边界）；
    * ``prepare_private_dir`` 不得无条件跟随符号链接容器（``_check_container`` 的拒绝必须存在）。
    """
    private_imports = _meteor_imports(Path("src/meteor/agent/private_dirs.py"))
    for mod in private_imports:
        assert not (mod == "meteor.app" or mod.startswith("meteor.app.")), (
            f"架构分层违规：agent/private_dirs.py 不应导入前端 {mod}"
        )
        assert not (mod == "meteor.testing" or mod.startswith("meteor.testing.")), (
            f"架构分层违规：agent/private_dirs.py 不应导入测试基座 {mod}"
        )
    assert private_imports <= {"meteor.permission.paths"}, (
        "agent/private_dirs.py 只应依赖路径判定（permission.paths），"
        f"实际：{sorted(private_imports)}"
    )

    engine_source = Path("src/meteor/permission/engine.py").read_text(encoding="utf-8")
    policy_source = Path("src/meteor/sandbox/policy.py").read_text(encoding="utf-8")
    assert "write_root" in engine_source and "_write_root" in engine_source, (
        "判定器必须真的读 boundary.write_root 才能执行写隔离"
    )
    assert "write_root" in policy_source, (
        "沙箱策略必须把可写根收窄到 boundary.write_root（bash 也写不了主工作区）"
    )

    private_source = Path("src/meteor/agent/private_dirs.py").read_text(encoding="utf-8")
    assert "_check_container" in private_source and "is_symlink" in private_source, (
        "私有目录容器被符号链接占用时必须拒绝（否则写隔离目录会指到工作区外）"
    )
    from meteor.agent.private_dirs import PRIVATE_AGENTS_DIR

    assert not PRIVATE_AGENTS_DIR.is_absolute(), (
        "私有目录是工作区内的相对约定目录（.meteor/agents），不是工作区外的宪法层"
    )
    assert PRIVATE_AGENTS_DIR.parts == (".meteor", "agents")
    assert "constitutional" not in private_source, (
        "私有目录不是宪法层——它靠 write_root 判定 + 沙箱策略约束，"
        "宪法层仍是工作区之外、模型永远碰不到的那批目录"
    )


def test_engineering_write_isolation_uses_git_worktree_safely_and_stays_in_agent_layer() -> None:
    """M7-8：工程档（git worktree）靠显式命令与回收顺序执行，不走拷贝 / cherry-pick。

    * ``agent/worktrees.py`` 只依赖标准库与 ``permission.paths``（不依赖前端 / 测试基座）；
    * 创建必须用 ``-b`` 且基于 ``HEAD``（``worktree add -b … HEAD``），不自动 stash；
    * 合并必须走 ``add -N`` + ``diff --binary`` + ``apply``，不得出现朴素拷贝 / cherry-pick；
    * 回收顺序是 ``unlock`` → ``prune`` → ``branch -D``（元数据还在时删分支会失败）；
    * ``worktrees`` 是工作区内 ``.meteor/worktrees`` 相对约定，容器被符号链接占用时拒绝。
    """
    worktree_path = Path("src/meteor/agent/worktrees.py")
    imports = _meteor_imports(worktree_path)
    for mod in imports:
        assert not (mod == "meteor.app" or mod.startswith("meteor.app.")), (
            f"架构分层违规：agent/worktrees.py 不应导入前端 {mod}"
        )
        assert not (mod == "meteor.testing" or mod.startswith("meteor.testing.")), (
            f"架构分层违规：agent/worktrees.py 不应导入测试基座 {mod}"
        )
    assert imports <= {"meteor.permission.paths"}, (
        "agent/worktrees.py 只应依赖路径判定（permission.paths），"
        f"实际：{sorted(imports)}"
    )

    source = worktree_path.read_text(encoding="utf-8")
    assert '"worktree", "add", "-b"' in source, "创建必须带 -b 且基于 HEAD"
    assert '"add", "-N"' in source, "新文件必须 add -N 才能进 diff"
    assert '"diff", "--binary"' in source, "补丁必须带 --binary（否则二进制丢且整批失败）"
    assert '"apply"' in source, "合并唯一路是在主工作区 git apply"
    assert "cherry-pick" not in source and "copy2" not in source and "shutil.copy" not in source, (
        "工程档合并不得用 cherry-pick 或朴素拷贝"
    )
    assert '"unlock"' in source and '"prune"' in source and '"branch", "-D"' in source, (
        "回收必须是 unlock → prune → branch -D（顺序敏感）"
    )
    assert 'WORKTREES_DIR = Path(".meteor") / "worktrees"' in source
    assert "WORKTREES_DIR.parts == (\".meteor\", \"worktrees\")" or (
        'WORKTREES_DIR = Path(".meteor") / "worktrees"' in source
    )
    from meteor.agent.worktrees import WORKTREES_DIR

    assert not WORKTREES_DIR.is_absolute()
    assert WORKTREES_DIR.parts == (".meteor", "worktrees")
    assert "is_symlink" in source, "容器 / 目标被符号链接占用时必须拒绝（否则 worktree 会指到工作区外）"

    tool_source = Path("src/meteor/agent/worktree_tool.py").read_text(encoding="utf-8")
    assert "merge_worktree" in tool_source and "WorktreeEvent" in tool_source
    assert "git commit" not in tool_source
