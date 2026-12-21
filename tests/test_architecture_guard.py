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


def test_app_renderers_do_not_access_private_agent_internals() -> None:
    """ADR-0011：前端渲染器（json_mode / repl）不得触碰核心循环私有函数或日志内部结构。"""
    for rel in ("src/meteor/app/json_mode.py", "src/meteor/app/repl.py"):
        source = Path(rel).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                assert node.attr not in ("_events", "_stream_reply", "_execute_tool_batch"), (
                    f"{rel} 违规访问了核心私有属性 {node.attr}"
                )
