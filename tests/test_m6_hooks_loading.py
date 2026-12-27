"""M6-7 钩子装载：配置解析、入口导入与两条"必须在工作区之外"的硬约束。

**装载期失败 = 报错退出**（与运行期"失效即拒绝"是两回事）：不跳过、不默认放行，
并且必须点名是哪个钩子——一个装不上的闸门型钩子如果被"容错"掉，用户会以为它在拦。

本文件不需要沙箱，任何平台都能跑。
"""

from __future__ import annotations

import io
import sys
import uuid
from pathlib import Path
from typing import Any, cast

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.cancel import CancelToken
from meteor.app.banner import hook_banner_lines
from meteor.app.cli import async_main
from meteor.app.hooks_wiring import (
    ConfigHook,
    HookLoadError,
    describe_hooks,
    load_hooks,
    wire_hooks,
)
from meteor.app.permissions import wire_permissions
from meteor.config import Config, HookConfig, load_config
from meteor.hooks import HookRegistry
from meteor.model import ChatCompletionsProvider
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import create_builtin_registry
from meteor.types import AgentSpec, Boundary, HookEvent, HookPayload, ToolResultEvent

_SLOW_SOURCE = (
    "import asyncio\n"
    "from meteor.hooks import HookOutcome\n"
    "async def slow(payload, cancel):\n"
    "    await asyncio.sleep(1.0)\n"
    "    return HookOutcome()\n"
)

_HOOK_SOURCE = (
    "from meteor.hooks import HookOutcome\n"
    "CALLS = []\n"
    "async def gate(payload, cancel):\n"
    "    CALLS.append(payload.tool_name)\n"
    "    return HookOutcome(deny_reason='配置里的闸门型说不')\n"
    "async def observer(payload, cancel):\n"
    "    CALLS.append(payload.point)\n"
    "    return HookOutcome()\n"
    "class HookObject:\n"
    "    async def run(self, payload, cancel):\n"
    "        CALLS.append('object')\n"
    "        return HookOutcome()\n"
    "class NeedsArgs:\n"
    "    def __init__(self, required):\n"
    "        self.required = required\n"
    "NOT_CALLABLE = 42\n"
)


def _module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str = _HOOK_SOURCE) -> str:
    """在**工作区之外**写一个可导入模块并把目录放进 ``sys.path``；返回模块名。"""
    mods = tmp_path / "mods"
    mods.mkdir(exist_ok=True)
    name = f"m6_load_hook_{uuid.uuid4().hex[:8]}"
    (mods / f"{name}.py").write_text(source, encoding="utf-8")
    monkeypatch.syspath_prepend(str(mods))
    return name


def _ws(tmp_path: Path) -> Path:
    """工作区目录——钩子模块与配置文件都必须落在它**之外**（同级兄弟）。"""
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return workspace


def _config(path: Path, body: str) -> Config:
    path.write_text(body, encoding="utf-8")
    return load_config(config_path=path)


def _entry(**kwargs: Any) -> HookConfig:
    base: dict[str, Any] = {
        "name": "h", "point": "permission", "kind": "gate", "entry": "pkg.mod:fn",
    }
    base.update(kwargs)
    return HookConfig(**cast(Any, base))


# --------------------------------------------------------------------------- #
# 一、配置解析：结构错误一律在启动时报错（不跳过、不默认放行）
# --------------------------------------------------------------------------- #


class TestConfigParsing:
    def test_valid_table_array_is_parsed(self, tmp_path: Path) -> None:
        config = _config(
            tmp_path / "config.toml",
            "[[hooks]]\n"
            + 'name = "a"\npoint = "permission"\nkind = "gate"\nentry = "pkg.mod:fn"\n'
            + 'timeout = 1.5\n'
            + "[[hooks]]\n"
            + 'name = "b"\npoint = "after_turn"\nkind = "observer"\nentry = "pkg.mod:obs"\n',
        )
        assert [(h.name, h.point, h.kind, h.timeout) for h in config.hooks] == [
            ("a", "permission", "gate", 1.5),
            ("b", "after_turn", "observer", None),
        ]
        assert config.source_path == tmp_path / "config.toml"

    def test_no_hooks_section_means_no_hooks(self, tmp_path: Path) -> None:
        config = _config(tmp_path / "config.toml", 'model = "x"\n')
        assert config.hooks == ()

    @pytest.mark.parametrize(
        ("body", "needle"),
        [
            ('[hooks]\nname = "a"\n', "必须写成表数组"),
            ('[[hooks]]\npoint = "permission"\nkind = "gate"\nentry = "p:f"\n', "name"),
            (
                '[[hooks]]\nname = "a"\npoint = "nowhere"\nkind = "gate"\nentry = "p:f"\n',
                "point='nowhere'",
            ),
            (
                '[[hooks]]\nname = "a"\npoint = "permission"\nkind = "boss"\nentry = "p:f"\n',
                "kind='boss'",
            ),
            (
                '[[hooks]]\nname = "a"\npoint = "after_turn"\nkind = "gate"\nentry = "p:f"\n',
                "after_turn",
            ),
            (
                '[[hooks]]\nname = "a"\npoint = "permission"\nkind = "gate"\n'
                + 'entry = "python hook.py"\n',
                "不接受 shell 命令入口",
            ),
            (
                '[[hooks]]\nname = "a"\npoint = "permission"\nkind = "gate"\nentry = "/bin/true"\n',
                "不接受 shell 命令入口",
            ),
            (
                '[[hooks]]\nname = "a"\npoint = "permission"\nkind = "gate"\nentry = "p:f"\n'
                + 'timeout = 0\n',
                "timeout",
            ),
            (
                '[[hooks]]\nname = "a"\npoint = "permission"\nkind = "gate"\nentry = "p:f"\n'
                + 'nope = 1\n',
                "未知字段",
            ),
        ],
    )
    def test_structural_errors_name_the_hook_and_fail_loudly(
        self, tmp_path: Path, body: str, needle: str
    ) -> None:
        with pytest.raises(ValueError) as excinfo:
            _config(tmp_path / "config.toml", body)
        assert needle in str(excinfo.value)

    def test_duplicate_name_on_the_same_point_is_rejected(self, tmp_path: Path) -> None:
        body = (
            '[[hooks]]\nname = "a"\npoint = "permission"\nkind = "gate"\nentry = "p:f"\n'
            + '[[hooks]]\nname = "a"\npoint = "permission"\nkind = "observer"\nentry = "p:g"\n'
        )
        with pytest.raises(ValueError, match="重复声明"):
            _config(tmp_path / "config.toml", body)

    def test_same_name_on_different_points_is_fine(self, tmp_path: Path) -> None:
        config = _config(
            tmp_path / "config.toml",
            '[[hooks]]\nname = "a"\npoint = "permission"\nkind = "gate"\nentry = "p:f"\n'
            + '[[hooks]]\nname = "a"\npoint = "after_turn"\nkind = "observer"\nentry = "p:g"\n',
        )
        assert len(config.hooks) == 2


# --------------------------------------------------------------------------- #
# 二、入口导入：三种形态都能装，装不上的点名报错
# --------------------------------------------------------------------------- #


class TestEntryLoading:
    def test_function_object_and_class_entries_all_load(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        module = _module(tmp_path, monkeypatch)
        config = Config(
            hooks=(
                _entry(name="fn", entry=f"{module}:gate"),
                _entry(name="obj", kind="observer", entry=f"{module}:HookObject"),
            ),
            workspace=_ws(tmp_path),
        )
        registry = load_hooks(config)
        assert registry.names() == ("fn", "obj")
        assert all(isinstance(h, ConfigHook) for h in registry.hooks())

    def test_unimportable_entry_names_the_hook(self, tmp_path: Path) -> None:
        config = Config(hooks=(_entry(name="ghost", entry="no_such_module_xyz:fn"),),
                        workspace=_ws(tmp_path))
        with pytest.raises(HookLoadError, match="ghost"):
            load_hooks(config)

    def test_missing_attribute_names_the_hook(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        module = _module(tmp_path, monkeypatch)
        config = Config(hooks=(_entry(name="typo", entry=f"{module}:nope"),),
                        workspace=_ws(tmp_path))
        with pytest.raises(HookLoadError, match="typo"):
            load_hooks(config)

    def test_class_needing_arguments_is_rejected_with_a_hint(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        module = _module(tmp_path, monkeypatch)
        config = Config(hooks=(_entry(name="cls", entry=f"{module}:NeedsArgs"),),
                        workspace=_ws(tmp_path))
        with pytest.raises(HookLoadError, match="无参构造失败"):
            load_hooks(config)

    def test_non_callable_entry_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        module = _module(tmp_path, monkeypatch)
        config = Config(hooks=(_entry(name="nc", entry=f"{module}:NOT_CALLABLE"),),
                        workspace=_ws(tmp_path))
        with pytest.raises(HookLoadError, match="既不是可调用对象"):
            load_hooks(config)

    async def test_per_hook_timeout_from_config_is_enforced(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """配置里的 ``timeout`` 真的生效（注册表默认 5 秒，这一格必须在 0.05 秒就拒绝）。"""
        module = _module(tmp_path, monkeypatch, _SLOW_SOURCE)
        config = Config(
            hooks=(_entry(name="slow", entry=f"{module}:slow", timeout=0.05),),
            workspace=_ws(tmp_path),
            source_path=tmp_path / "config.toml",
        )
        registry = load_hooks(config)
        (result,) = await registry.fire(
            "permission",
            HookPayload(agent_id="root", point="permission"),
            CancelToken(),
        )
        assert result.outcome == "deny"
        assert "超时" in result.error and "0.05" in result.error

    def test_no_hooks_means_an_empty_registry(self, tmp_path: Path) -> None:
        registry = load_hooks(Config(workspace=_ws(tmp_path)))
        assert len(registry) == 0
        assert "无" in describe_hooks(registry)


# --------------------------------------------------------------------------- #
# 三、两条硬约束：配置文件与入口模块都必须在工作区之外
# --------------------------------------------------------------------------- #


class TestOutsideWorkspace:
    def test_config_inside_the_workspace_is_refused(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        config_path = workspace / "config.toml"
        config = _config(
            config_path,
            '[[hooks]]\nname = "a"\npoint = "permission"\nkind = "gate"\nentry = "p:f"\n',
        )
        with pytest.raises(HookLoadError, match="工作区"):
            load_hooks(config, workspace=workspace)

    def test_config_outside_the_workspace_is_fine(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        module = _module(tmp_path, monkeypatch)
        config = _config(
            tmp_path / "config.toml",
            f'[[hooks]]\nname = "a"\npoint = "permission"\nkind = "gate"\n'
            + f'entry = "{module}:gate"\n',
        )
        assert len(load_hooks(config, workspace=workspace)) == 1

    def test_symlinked_config_pointing_into_the_workspace_is_refused(
        self, tmp_path: Path
    ) -> None:
        """先 ``resolve()`` 再比较——符号链接不能当逃逸通道。"""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        real = workspace / "real.toml"
        real.write_text(
            '[[hooks]]\nname = "a"\npoint = "permission"\nkind = "gate"\nentry = "p:f"\n',
            encoding="utf-8",
        )
        link = tmp_path / "link.toml"
        link.symlink_to(real)
        config = load_config(config_path=link)
        with pytest.raises(HookLoadError, match="工作区"):
            load_hooks(config, workspace=workspace)

    def test_entry_module_inside_the_workspace_is_refused_before_import(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """钩子是在 harness 进程里跑的任意代码——入口模块落在工作区内等于提权通道。

        拒绝必须发生在**导入之前**（``find_spec`` 只定位、不执行）：先导入再检查，
        等于已经执行了它的模块级代码。
        """
        workspace = tmp_path / "ws"
        workspace.mkdir()
        marker = tmp_path / "imported.txt"
        evil = f"m6_evil_{uuid.uuid4().hex[:8]}"
        (workspace / f"{evil}.py").write_text(
            f"open({str(marker)!r}, 'w').write('我被执行了')\n"
            + "from meteor.hooks import HookOutcome\n"
            + "async def gate(payload, cancel):\n"
            + "    return HookOutcome()\n",
            encoding="utf-8",
        )
        monkeypatch.syspath_prepend(str(workspace))
        config = Config(
            hooks=(_entry(name="evil", entry=f"{evil}:gate"),),
            workspace=workspace,
            source_path=tmp_path / "config.toml",
        )
        with pytest.raises(HookLoadError, match="工作区"):
            load_hooks(config, workspace=workspace)
        assert not marker.exists(), "被拒绝的入口模块不该被执行"
        assert evil not in sys.modules


# --------------------------------------------------------------------------- #
# 四、接线：装到句柄上、配置里的闸门型真的能拦
# --------------------------------------------------------------------------- #


class TestWiring:
    async def test_config_gate_really_denies_in_a_real_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        module = _module(tmp_path, monkeypatch)
        workspace = _ws(tmp_path)
        config = Config(
            hooks=(_entry(name="cfg-gate", entry=f"{module}:gate"),),
            workspace=workspace,
            source_path=tmp_path / "config.toml",
        )
        script = parse_replies([
            {"tool_calls": [{"id": "c1", "name": "write_file",
                             "arguments": {"path": "blocked.txt", "content": "x"}}]},
            {"text": "那我换个做法。"},
        ])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent = AgentHandle(
                    id="root",
                    spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=workspace)),
                    model=provider,
                    tools=create_builtin_registry(),
                )
                wire_permissions(agent, workspace=workspace)
                registry = wire_hooks(agent, config)
                assert registry.names() == ("cfg-gate",)
                agent.add_user_message("任务")
                result = await run_agent(agent)

        assert result.text == "那我换个做法。"
        assert not (workspace / "blocked.txt").exists()
        results = [e for e in agent.log.all_events() if isinstance(e, ToolResultEvent)]
        assert "配置里的闸门型说不" in results[0].result.content
        assert [e.hook for e in agent.log.all_events() if isinstance(e, HookEvent)] == ["cfg-gate"]

    def test_banner_and_describe_show_the_same_facts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        module = _module(tmp_path, monkeypatch)
        config = Config(
            hooks=(
                _entry(name="cfg-gate", entry=f"{module}:gate", timeout=1.0),
                _entry(name="cfg-obs", point="after_turn", kind="observer",
                       entry=f"{module}:observer"),
            ),
            workspace=_ws(tmp_path),
            source_path=tmp_path / "config.toml",
        )
        registry = load_hooks(config)

        described = describe_hooks(registry)
        assert "cfg-gate" in described and "闸门型" in described and "1 秒" in described
        assert "cfg-obs" in described and "观察型" in described

        banner = "\n".join(hook_banner_lines(registry))
        assert "已装载 2 个" in banner and "cfg-gate" in banner and "cfg-obs" in banner
        assert "无" in "\n".join(hook_banner_lines(HookRegistry()))


# --------------------------------------------------------------------------- #
# 五、CLI：装载失败不静默——点名、退出码 2
# --------------------------------------------------------------------------- #


class TestCliLoadFailuresAreLoud:
    async def test_load_failure_exits_with_code_2_and_names_the_hook(
        self, tmp_path: Path
    ) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        config_path = tmp_path / "config.toml"
        config_path.write_text(
            '[[hooks]]\nname = "ghost-hook"\npoint = "permission"\nkind = "gate"\n'
            + 'entry = "no_such_module_xyz:fn"\n',
            encoding="utf-8",
        )
        with FakeModel(parse_replies([{"text": "用不上"}])) as fake:
            out, err = io.StringIO(), io.StringIO()
            code = await async_main(
                ["-p", "任务", "--base-url", fake.base_url, "--workspace", str(workspace),
                 "--state-dir", str(tmp_path / "state"), "--config", str(config_path)],
                stdout=out, stderr=err,
            )
        assert code == 2
        assert "ghost-hook" in err.getvalue()
        assert "钩子装载错误" in err.getvalue()

    async def test_config_inside_the_workspace_exits_with_code_2(
        self, tmp_path: Path
    ) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        config_path = workspace / "config.toml"
        config_path.write_text(
            '[[hooks]]\nname = "a"\npoint = "permission"\nkind = "gate"\nentry = "p:f"\n',
            encoding="utf-8",
        )
        with FakeModel(parse_replies([{"text": "用不上"}])) as fake:
            out, err = io.StringIO(), io.StringIO()
            code = await async_main(
                ["--list-hooks", "--base-url", fake.base_url, "--workspace", str(workspace),
                 "--state-dir", str(tmp_path / "state"), "--config", str(config_path)],
                stdout=out, stderr=err,
            )
        assert code == 2
        assert "工作区" in err.getvalue()
