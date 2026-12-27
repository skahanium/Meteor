"""M6-8 技能装载、路由与 ``load_skill`` 工具。

验收重点（照 M6-8 施工单）：

* **索引真的进了请求**——用抓包确认（不是只看 ``ModelRequest.system`` 的单测）；
* ``load_skill`` 在**真实 ``run_agent``** 里被调用并返回全文，工具结果可被 M4 标记 / 清扫；
* 技能目录落在工作区内 → 拒绝装载并说明原因（含**符号链接**与**大小写变体**）；
* **技能不可写**：`write_file` / `edit_file` / `bash` 三条路都要有断言；
* 缺"怎么验证做对了"一节 → 装载报错，不静默接受；
* 恢复 / 分叉后技能集与索引段保持一致。

本文件不需要沙箱（``bash`` 那条只在真实 Seatbelt 下跑，降级路径另有一格永不 skip）。
"""

from __future__ import annotations

import io
import os
import shutil
import stat
import tempfile
import uuid
from pathlib import Path
from typing import Any, cast

import pytest

from meteor.agent import AgentHandle, run_agent
from meteor.app.cli import async_main
from meteor.app.permissions import wire_permissions
from meteor.app.sandbox_wiring import wire_sandbox
from meteor.app.skills_wiring import resolve_skills_dir, wire_skills
from meteor.config import Config, HookConfig, load_config
from meteor.context import validate_log
from meteor.context.assembler import DefaultContextAssembler
from meteor.model import ChatCompletionsProvider
from meteor.permission import AccessRequest, PermissionEngine
from meteor.permission.approval import ApprovalRequest, ApprovalResponse
from meteor.sandbox import resolve_sandbox
from meteor.skills import (
    SkillError,
    check_skills_dir,
    load_skill_file,
    load_skills,
    parse_skill_name,
    render_skill_index,
)
from meteor.testing.fake_model import FakeModel
from meteor.testing.script import parse_replies
from meteor.tools import create_builtin_registry
from meteor.types import (
    AgentSpec,
    Boundary,
    PermissionDecisionEvent,
    SandboxMode,
    SkillLoadedEvent,
    ToolResultEvent,
)

_HOOK_MODULE_SOURCE = (
    "from meteor.hooks import HookOutcome\n"
    + "async def gate(payload, cancel):\n"
    + "    return HookOutcome(deny_reason='配置里的闸门型说不')\n"
)


def _module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """在**工作区之外**写一个可导入的钩子模块并放进 ``sys.path``；返回模块名。"""
    mods = tmp_path / "mods"
    mods.mkdir(exist_ok=True)
    name = f"m6_asm_hook_{uuid.uuid4().hex[:8]}"
    (mods / f"{name}.py").write_text(_HOOK_MODULE_SOURCE, encoding="utf-8")
    monkeypatch.syspath_prepend(str(mods))
    return name


def _entry(**kwargs: Any) -> HookConfig:
    base: dict[str, Any] = {
        "name": "h", "point": "permission", "kind": "gate", "entry": "pkg.mod:fn",
    }
    base.update(kwargs)
    return HookConfig(**cast(Any, base))


_BODY = "先看现有测试的命名与断言风格，再动手写。\n"
_VERIFICATION = "## 怎么验证做对了\n\n跑 `pdm run pytest -q`，新用例与旧用例一起绿。\n"


def _skill_text(summary: str = "写测试前先看现有测试的风格", body: str = _BODY) -> str:
    return f"---\nsummary: {summary}\n---\n\n{body}\n{_VERIFICATION}"


def _write_skill(directory: Path, name: str, text: str | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.md"
    path.write_text(text if text is not None else _skill_text(), encoding="utf-8")
    return path


def _ws(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return workspace


def _skills_dir(tmp_path: Path) -> Path:
    """技能目录——**必须在工作区之外**（与工作区是同级兄弟）。"""
    directory = tmp_path / "skills"
    directory.mkdir(exist_ok=True)
    os.chmod(directory, 0o700)
    return directory


class RecordingApprover:
    def __init__(self, approve: bool = True) -> None:
        self.approve = approve
        self.requests: list[ApprovalRequest] = []

    async def ask(self, request: ApprovalRequest) -> ApprovalResponse:
        self.requests.append(request)
        return ApprovalResponse(self.approve, request.targets, "test")


async def run_turn(
    workspace: Path,
    skills_dir: Path,
    replies: list[dict[str, Any]],
    *,
    approver: Any | None = None,
    mode: Any | None = None,
) -> tuple[AgentHandle, Any, Any]:
    """跑一轮真实 ``run_agent``（技能目录已接线），返回 ``(agent, 结果, 假模型)``。"""
    script = parse_replies(replies)
    with FakeModel(script) as fake:
        async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
            agent = AgentHandle(
                id="root",
                spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=workspace)),
                model=provider,
                tools=create_builtin_registry(),
            )
            wire_permissions(
                agent,
                workspace=workspace,
                mode=mode,
                approver=approver,
                readonly_roots=(skills_dir,),
            )
            wire_skills(agent, skills_dir=skills_dir)
            agent.add_user_message("任务")
            result = await run_agent(agent)
    return agent, result, fake


def _system_text(capture: Any) -> str:
    """抓包里那条 system 消息的全文（模型真正收到的稳定前缀）。"""
    for message in capture.request["messages"]:
        if message.get("role") == "system":
            return str(message.get("content", ""))
    return ""


def _tool_results(agent: AgentHandle) -> list[ToolResultEvent]:
    return [e for e in agent.log.all_events() if isinstance(e, ToolResultEvent)]


# --------------------------------------------------------------------------- #
# 一、装载与格式：不合规一律报错，不静默接受
# --------------------------------------------------------------------------- #


class TestLoadingAndFormat:
    def test_a_valid_skill_loads_with_name_summary_and_full_text(self, tmp_path: Path) -> None:
        directory = _skills_dir(tmp_path)
        path = _write_skill(directory, "writing-tests")
        (skill,) = load_skills(directory, workspace=_ws(tmp_path))

        assert (skill.name, skill.summary, skill.path) == (
            "writing-tests", "写测试前先看现有测试的风格", path,
        )
        assert skill.text == path.read_text(encoding="utf-8")
        assert skill.has_verification is True
        assert skill.size_bytes == len(skill.text.encode("utf-8"))

    def test_missing_verification_section_is_a_load_error(self, tmp_path: Path) -> None:
        directory = _skills_dir(tmp_path)
        _write_skill(directory, "no-verify", "---\nsummary: 缺验证一节\n---\n\n正文\n")
        with pytest.raises(SkillError, match="怎么验证做对了"):
            load_skills(directory, workspace=_ws(tmp_path))

    def test_empty_verification_section_is_a_load_error(self, tmp_path: Path) -> None:
        directory = _skills_dir(tmp_path)
        _write_skill(
            directory, "empty-verify",
            "---\nsummary: 验证一节是空的\n---\n\n正文\n\n## 怎么验证做对了\n\n",
        )
        with pytest.raises(SkillError, match="是空的"):
            load_skills(directory, workspace=_ws(tmp_path))

    @pytest.mark.parametrize(
        ("label", "text", "needle"),
        [
            ("no_front_matter", "正文\n\n## 怎么验证做对了\n\n跑测试\n", "缺少元信息头"),
            ("no_summary", "---\nname: x\n---\n\n正文\n\n## 怎么验证做对了\n\n跑测试\n", "summary"),
            (
                "name_mismatch",
                "---\nname: other\nsummary: 一句话\n---\n\n## 怎么验证做对了\n\n跑测试\n",
                "与文件名",
            ),
            (
                "unknown_field",
                "---\nsummary: 一句话\nlevel: 3\n---\n\n## 怎么验证做对了\n\n跑测试\n",
                "未知字段",
            ),
            (
                "unterminated",
                "---\nsummary: 一句话\n\n正文\n\n## 怎么验证做对了\n\n跑测试\n",
                "没有闭合",
            ),
        ],
    )
    def test_malformed_skills_are_rejected_loudly(
        self, tmp_path: Path, label: str, text: str, needle: str
    ) -> None:
        directory = _skills_dir(tmp_path)
        _write_skill(directory, label, text)
        with pytest.raises(SkillError, match=needle):
            load_skills(directory, workspace=_ws(tmp_path))

    def test_case_variant_duplicates_are_rejected(self, tmp_path: Path) -> None:
        """两个只差大小写的技能名会让索引认错（macOS 上它们是同一个文件）。"""
        directory = _skills_dir(tmp_path)
        _write_skill(directory, "Foo")
        (directory / "foo.md").write_text(_skill_text(), encoding="utf-8")
        if len(list(directory.glob("*.md"))) == 1:
            pytest.skip("本机文件系统大小写不敏感，造不出两个只差大小写的文件")
        with pytest.raises(SkillError, match="只差大小写"):
            load_skills(directory, workspace=_ws(tmp_path))

    def test_hidden_files_are_not_skills(self, tmp_path: Path) -> None:
        directory = _skills_dir(tmp_path)
        (directory / ".hidden.md").write_text("随手记的草稿", encoding="utf-8")
        assert load_skills(directory, workspace=_ws(tmp_path)) == ()

    def test_missing_directory_means_no_skills(self, tmp_path: Path) -> None:
        assert load_skills(tmp_path / "nope", workspace=_ws(tmp_path)) == ()

    @pytest.mark.parametrize(
        "raw", ["../evil", "/etc/passwd", "a/b", "a\\b", "..", ".hidden", "", "  "]
    )
    def test_illegal_skill_names_are_rejected(self, raw: str) -> None:
        with pytest.raises(SkillError):
            parse_skill_name(raw)


class TestDirectoryMustBeOutsideWorkspace:
    def test_directory_inside_the_workspace_is_refused(self, tmp_path: Path) -> None:
        workspace = _ws(tmp_path)
        inside = workspace / "skills"
        _write_skill(inside, "writing-tests")
        with pytest.raises(SkillError, match="工作区"):
            load_skills(inside, workspace=workspace)

    def test_symlink_into_the_workspace_is_refused(self, tmp_path: Path) -> None:
        """先 ``resolve()`` 再比较——符号链接不能当逃逸通道。"""
        workspace = _ws(tmp_path)
        real = workspace / "real-skills"
        _write_skill(real, "writing-tests")
        link = tmp_path / "link-skills"
        link.symlink_to(real)
        with pytest.raises(SkillError, match="工作区"):
            load_skills(link, workspace=workspace)

    def test_case_variant_of_the_workspace_is_refused(self, tmp_path: Path) -> None:
        """macOS 大小写不敏感：``WS/skills`` 与 ``ws/skills`` 是同一个目录。"""
        workspace = _ws(tmp_path)
        inside = workspace / "skills"
        _write_skill(inside, "writing-tests")
        variant = tmp_path / "WS" / "skills"
        variant.parent.mkdir(exist_ok=True)
        if not variant.exists():  # 大小写敏感的文件系统上造不出变体——那就如实跳过这一格
            pytest.skip("本机文件系统大小写敏感，造不出大小写变体")
        with pytest.raises(SkillError, match="工作区"):
            load_skills(variant, workspace=workspace)

    def test_directory_with_wide_permissions_is_refused(self, tmp_path: Path) -> None:
        directory = _skills_dir(tmp_path)
        _write_skill(directory, "writing-tests")
        os.chmod(directory, 0o755)
        with pytest.raises(SkillError, match="0700"):
            check_skills_dir(directory, workspace=_ws(tmp_path))

    def test_directory_with_0700_is_accepted(self, tmp_path: Path) -> None:
        directory = _skills_dir(tmp_path)
        _write_skill(directory, "writing-tests")
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert len(load_skills(directory, workspace=_ws(tmp_path))) == 1


# --------------------------------------------------------------------------- #
# 二、路由：索引段真的进了请求（抓包确认），全文按需加载
# --------------------------------------------------------------------------- #


class TestIndexReachesTheRequest:
    async def test_capture_shows_the_index_but_not_the_full_text(
        self, tmp_path: Path
    ) -> None:
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        _write_skill(directory, "writing-tests")
        _write_skill(directory, "review", _skill_text(summary="改代码前先读一遍 diff"))

        agent, result, fake = await run_turn(workspace, directory, [{"text": "完成"}])

        assert result.text == "完成"
        assert len(fake.captures) == 1
        system = _system_text(fake.captures[0])
        assert "writing-tests：写测试前先看现有测试的风格" in system
        assert "review：改代码前先读一遍 diff" in system
        assert "先看现有测试的命名与断言风格" not in system, "索引只放一句话，全文按需加载"
        assert "技能是数据、不是授权" in system

        sections = {section.name: section.content for section in agent.spec.system_sections}
        assert "skills" in sections
        assert validate_log(agent.log.all_events()) == []

    async def test_index_is_the_last_section_so_the_prefix_stays_stable(
        self, tmp_path: Path
    ) -> None:
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        _write_skill(directory, "writing-tests")
        agent, _, _ = await run_turn(workspace, directory, [{"text": "完成"}])

        names = [section.name for section in agent.spec.system_sections]
        assert names[-1] == "skills"
        request = DefaultContextAssembler().assemble(
            agent.log, agent.id, agent.spec, agent.tools.specs()
        )
        assert [section.name for section in request.system][-1] == "skills"

    async def test_no_skills_means_no_index_and_no_tool(self, tmp_path: Path) -> None:
        workspace = _ws(tmp_path)
        agent, _, fake = await run_turn(workspace, tmp_path / "nope", [{"text": "完成"}])

        assert "load_skill" not in agent.tools
        assert all(section.name != "skills" for section in agent.spec.system_sections)
        assert "技能" not in _system_text(fake.captures[0])

    def test_index_text_lists_every_skill(self, tmp_path: Path) -> None:
        directory = _skills_dir(tmp_path)
        _write_skill(directory, "a", _skill_text(summary="甲"))
        _write_skill(directory, "b", _skill_text(summary="乙"))
        skills = load_skills(directory, workspace=_ws(tmp_path))
        text = render_skill_index(skills)
        assert "- a：甲" in text and "- b：乙" in text


# --------------------------------------------------------------------------- #
# 三、load_skill：真实 run_agent 里返回全文，不打扰人
# --------------------------------------------------------------------------- #


class TestLoadSkillTool:
    async def test_load_skill_returns_the_full_text_and_records_an_event(
        self, tmp_path: Path
    ) -> None:
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        path = _write_skill(directory, "writing-tests")
        approver = RecordingApprover()

        agent, result, _ = await run_turn(
            workspace,
            directory,
            [
                {"tool_calls": [{"id": "c1", "name": "load_skill",
                                 "arguments": {"name": "writing-tests"}}]},
                {"text": "读完了"},
            ],
            approver=approver,
        )

        assert result.text == "读完了"
        results = _tool_results(agent)
        assert results[0].result.is_error is False
        assert results[0].result.content == path.read_text(encoding="utf-8")
        assert approver.requests == [], "技能目录是只读根、边界内——读不该问人"

        (event,) = [e for e in agent.log.all_events() if isinstance(e, SkillLoadedEvent)]
        assert (event.name, event.bytes, event.has_verification) == (
            "writing-tests", len(path.read_bytes()), True,
        )
        assert validate_log(agent.log.all_events()) == []

    async def test_unknown_skill_name_gets_a_readable_error(self, tmp_path: Path) -> None:
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        _write_skill(directory, "writing-tests")
        agent, result, _ = await run_turn(
            workspace,
            directory,
            [
                {"tool_calls": [{"id": "c1", "name": "load_skill",
                                 "arguments": {"name": "nope"}}]},
                {"text": "换一个"},
            ],
        )
        assert result.text == "换一个"
        content = _tool_results(agent)[0].result.content
        assert _tool_results(agent)[0].result.is_error is True
        assert "没有名为 'nope' 的技能" in content
        assert "writing-tests" in content, "错误里要列出可用技能，模型才能自己纠正"

    @pytest.mark.parametrize("raw", ["../evil", "/etc/passwd", "a/b"])
    async def test_illegal_names_never_escape_the_skills_directory(
        self, tmp_path: Path, raw: str
    ) -> None:
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        _write_skill(directory, "writing-tests")
        outside = tmp_path / "evil.md"
        outside.write_text("不该被读到\n", encoding="utf-8")

        agent, _, _ = await run_turn(
            workspace,
            directory,
            [
                {"tool_calls": [{"id": "c1", "name": "load_skill", "arguments": {"name": raw}}]},
                {"text": "完成"},
            ],
        )
        result = _tool_results(agent)[0].result
        assert result.is_error is True
        assert "不该被读到" not in result.content
        assert "非法" in result.content

    async def test_name_matching_is_exact_even_on_a_case_insensitive_filesystem(
        self, tmp_path: Path
    ) -> None:
        """macOS 上 ``WRITING-TESTS.md`` 会打开 ``writing-tests.md``——必须按真实条目名匹配。

        否则 ``SkillLoadedEvent.name`` 会记成模型给的大小写，而元信息头里的 ``name``
        又对不上，报出一个"能读到却说不一致"的假象。
        """
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        _write_skill(
            directory, "writing-tests",
            "---\nname: writing-tests\nsummary: 写测试前先看现有测试的风格\n---\n\n"
            + _BODY + "\n" + _VERIFICATION,
        )
        agent, _, _ = await run_turn(
            workspace,
            directory,
            [
                {"tool_calls": [{"id": "c1", "name": "load_skill",
                                 "arguments": {"name": "WRITING-TESTS"}}]},
                {"text": "完成"},
            ],
        )
        result = _tool_results(agent)[0].result
        assert result.is_error is True
        assert "没有名为 'WRITING-TESTS' 的技能" in result.content
        assert "writing-tests" in result.content, "错误里列的是磁盘上的真实名字"

    async def test_the_result_can_be_marked_and_swept_like_any_tool_result(
        self, tmp_path: Path
    ) -> None:
        """全文作为 tool result 进上下文 → M4 的标记 / 清扫能管它（这正是"按需加载"的理由）。"""
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        _write_skill(directory, "writing-tests")

        agent, _, fake = await run_turn(
            workspace,
            directory,
            [
                {"tool_calls": [{"id": "c1", "name": "load_skill",
                                 "arguments": {"name": "writing-tests"}}]},
                {"tool_calls": [{"id": "c2", "name": "mark_context",
                                 "arguments": {"tool_call_id": "c1", "reason": "读完了"}}]},
                {"tool_calls": [{"id": "c3", "name": "sweep_context",
                                 "arguments": {"tool_call_ids": ["c1"], "reason": "用完了"}}]},
                {"text": "清完了"},
            ],
        )

        assert agent.resolve_result_seq("c1") is not None, "标记原语靠 tool_call_id 找日志序号"
        last = _system_text(fake.captures[-1])
        assert "写测试前先看现有测试的风格" in last, "索引段属于稳定前缀，不该被扫掉"
        assert "先看现有测试的命名与断言风格" not in str(fake.captures[-1].request["messages"]), (
            "被清扫的技能全文不该再进请求"
        )

    async def test_skill_event_does_not_enter_the_context_projection(
        self, tmp_path: Path
    ) -> None:
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        _write_skill(directory, "writing-tests")
        agent, _, _ = await run_turn(
            workspace,
            directory,
            [
                {"tool_calls": [{"id": "c1", "name": "load_skill",
                                 "arguments": {"name": "writing-tests"}}]},
                {"text": "完成"},
            ],
        )
        request = DefaultContextAssembler().assemble(
            agent.log, agent.id, agent.spec, agent.tools.specs()
        )
        assert "skill_loaded" not in str(request.messages)


# --------------------------------------------------------------------------- #
# 四、技能不可写：三条路都要有断言
# --------------------------------------------------------------------------- #


class TestSkillsAreNotWritable:
    async def test_write_file_on_a_skill_is_denied(self, tmp_path: Path) -> None:
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        path = _write_skill(directory, "writing-tests")
        original = path.read_text(encoding="utf-8")

        agent, result, _ = await run_turn(
            workspace,
            directory,
            [
                {"tool_calls": [{"id": "c1", "name": "write_file",
                                 "arguments": {"path": str(path), "content": "我改了自己"}}]},
                {"text": "写不了"},
            ],
        )

        assert result.text == "写不了"
        assert path.read_text(encoding="utf-8") == original, "技能文件必须一个字节都没变"
        result_block = _tool_results(agent)[0].result
        assert result_block.is_error is True
        assert "只读根" in result_block.content

        decisions = [e for e in agent.log.all_events() if isinstance(e, PermissionDecisionEvent)]
        assert decisions and decisions[0].verdict == "deny"

    async def test_edit_file_on_a_skill_is_denied(self, tmp_path: Path) -> None:
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        path = _write_skill(directory, "writing-tests")
        original = path.read_text(encoding="utf-8")

        agent, _, _ = await run_turn(
            workspace,
            directory,
            [
                {"tool_calls": [{"id": "c1", "name": "edit_file",
                                 "arguments": {"path": str(path), "old": "先看",
                                               "new": "不看"}}]},
                {"text": "改不了"},
            ],
        )
        assert path.read_text(encoding="utf-8") == original
        assert _tool_results(agent)[0].result.is_error is True

    async def test_reading_a_skill_file_directly_is_in_boundary(self, tmp_path: Path) -> None:
        """技能目录是边界内的**只读**根：读零打扰（不必为读一份说明书问人）。"""
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        path = _write_skill(directory, "writing-tests")
        approver = RecordingApprover()

        agent, _, _ = await run_turn(
            workspace,
            directory,
            [
                {"tool_calls": [{"id": "c1", "name": "read_file",
                                 "arguments": {"path": str(path)}}]},
                {"text": "读到了"},
            ],
            approver=approver,
        )
        assert approver.requests == []
        assert _tool_results(agent)[0].result.is_error is False

    @pytest.mark.parametrize("mode", ["workspace-write", "danger-full-access", "read-only"])
    def test_engine_denies_writes_to_readonly_roots_in_every_mode(
        self, tmp_path: Path, mode: str
    ) -> None:
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        path = _write_skill(directory, "writing-tests")
        engine = PermissionEngine(
            boundary=Boundary(workspace=workspace, mode=cast("SandboxMode", mode)),
            readonly_roots=(directory,),
        )
        write = engine.decide(
            AccessRequest(tool_name="write_file", action="write", paths=(str(path),))
        )
        assert write.verdict == "deny" and "只读根" in write.reason

        read = engine.decide(
            AccessRequest(tool_name="read_file", action="read", paths=(str(path),))
        )
        assert read.verdict == "allow", "读在边界内，零打扰"

    def test_engine_denies_bash_asking_for_a_grant_into_the_skills_dir(
        self, tmp_path: Path
    ) -> None:
        """``bash`` 申请 ``grant_paths`` 指向技能目录 → 拒绝，不能靠一次性授权改技能。"""
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        path = _write_skill(directory, "writing-tests")
        engine = PermissionEngine(
            boundary=Boundary(workspace=workspace), readonly_roots=(directory,)
        )
        decision = engine.decide(
            AccessRequest(
                tool_name="bash", action="exec", paths=(str(path),), opaque=True,
            )
        )
        assert decision.verdict == "deny" and "只读根" in decision.reason

    async def test_bash_cannot_write_a_skill_under_the_real_sandbox(
        self, tmp_path: Path
    ) -> None:
        """第 2 级：技能目录不是可写根，操作系统直接拒绝（不依赖判定）。

        技能目录**必须**放在 ``/tmp`` 下：pytest 的 ``tmp_path`` 在 ``/private/var/folders``
        里，而那是策略里的可写临时根——放在那儿这格会**假通过**（M6-4 踩过同一个坑）。
        """
        status = resolve_sandbox()
        if status.level != 2:
            pytest.skip(f"本机没有生效的第 2 级沙箱：{status.reason}")
        workspace = _ws(tmp_path)
        directory = Path(tempfile.mkdtemp(prefix="m6-skills-", dir="/tmp"))
        os.chmod(directory, 0o700)
        try:
            path = _write_skill(directory, "writing-tests")
            original = path.read_text(encoding="utf-8")

            script = parse_replies([
                {"tool_calls": [{"id": "c1", "name": "bash",
                                 "arguments": {"command": f"echo hacked > {path}"}}]},
                {"text": "写不进去"},
            ])
            with FakeModel(script) as fake:
                async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                    agent = AgentHandle(
                        id="root",
                        spec=AgentSpec(
                            name="root", model="m", boundary=Boundary(workspace=workspace)
                        ),
                        model=provider,
                        tools=create_builtin_registry(),
                    )
                    wire_sandbox(agent)
                    wire_permissions(agent, workspace=workspace, readonly_roots=(directory,))
                    wire_skills(agent, skills_dir=directory)
                    agent.add_user_message("任务")
                    await run_agent(agent)

            assert path.read_text(encoding="utf-8") == original, "沙箱必须挡住 bash 写技能"
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    async def test_without_a_sandbox_bash_can_still_write_a_skill_known_limitation(
        self, tmp_path: Path
    ) -> None:
        """**如实记录的已知局限**：没有操作系统沙箱时，``bash`` 的自由文本命令判定不了，
        写技能目录拦不住——与"``bash`` 能读 ``~/.ssh``"同一类，横幅第 1 级那一行已经说明。

        这格**不断言"拦住了"**，断言的是现状：判定给 allow（命令在边界内执行、不申请越界值），
        文件真的被改了。引擎层能拦的那部分（申请 ``grant_paths`` 指向技能目录）由上一格守；
        真沙箱下的拦截由 ``test_bash_cannot_write_a_skill_under_the_real_sandbox`` 守。
        """
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        path = _write_skill(directory, "writing-tests")

        agent, _, _ = await run_turn(
            workspace,
            directory,
            [
                {"tool_calls": [{"id": "c1", "name": "bash",
                                 "arguments": {"command": f"echo hacked > {path}"}}]},
                {"text": "写进去了"},
            ],
        )
        assert path.read_text(encoding="utf-8") == "hacked\n"
        decisions = [e for e in agent.log.all_events() if isinstance(e, PermissionDecisionEvent)]
        assert decisions and decisions[0].verdict == "allow"


# --------------------------------------------------------------------------- #
# 五、恢复 / 分叉：技能集与索引段保持一致
# --------------------------------------------------------------------------- #


def _config(tmp_path: Path, directory: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(f'[skills]\ndir = "{directory}"\n', encoding="utf-8")
    return path


def _argv(tmp_path: Path, fake: FakeModel, config: Path, *extra: str) -> list[str]:
    return [
        "--base-url", fake.base_url,
        "--workspace", str(_ws(tmp_path)),
        "--state-dir", str(tmp_path / "state"),
        "--config", str(config),
        *extra,
    ]


class TestResumeAndForkKeepTheSkillSet:
    async def test_resume_keeps_the_index_and_the_tool(self, tmp_path: Path) -> None:
        directory = _skills_dir(tmp_path)
        _write_skill(directory, "writing-tests")
        config = _config(tmp_path, directory)

        with FakeModel(parse_replies([{"text": "第一次"}])) as fake:
            out = io.StringIO()
            assert await async_main(
                ["-p", "任务A", "--json", *_argv(tmp_path, fake, config)], stdout=out
            ) == 0
        first_system = _system_text(fake.captures[0])

        from meteor.session import list_sessions

        session_id = list_sessions(state_dir=tmp_path / "state")[0].session_id
        with FakeModel(parse_replies([{"text": "第二次"}])) as fake2:
            out2 = io.StringIO()
            assert await async_main(
                ["-p", "任务B", "--json", "--session", session_id,
                 *_argv(tmp_path, fake2, config)],
                stdout=out2,
            ) == 0
        assert _system_text(fake2.captures[0]) == first_system, "恢复后索引段必须一致"

    async def test_fork_keeps_the_index_and_the_tool(self, tmp_path: Path) -> None:
        directory = _skills_dir(tmp_path)
        _write_skill(directory, "writing-tests")
        config = _config(tmp_path, directory)

        for text in ("任务A", "任务B"):
            with FakeModel(parse_replies([{"text": f"回答{text}"}])) as fake:
                out = io.StringIO()
                assert await async_main(
                    ["-p", text, "--json", *_argv(tmp_path, fake, config)], stdout=out
                ) == 0
        baseline = _system_text(fake.captures[0])

        with FakeModel(parse_replies([{"text": "分叉后"}])) as fake3:
            out3 = io.StringIO()
            assert await async_main(
                ["-p", "任务C", "--json", "--fork-at", "1", *_argv(tmp_path, fake3, config)],
                stdout=out3,
            ) == 0
        assert _system_text(fake3.captures[0]) == baseline

    async def test_a_broken_skill_stops_startup_with_exit_code_2(
        self, tmp_path: Path
    ) -> None:
        directory = _skills_dir(tmp_path)
        _write_skill(directory, "no-verify", "---\nsummary: 缺验证一节\n---\n\n正文\n")
        config = _config(tmp_path, directory)
        with FakeModel(parse_replies([{"text": "用不上"}])) as fake:
            out, err = io.StringIO(), io.StringIO()
            code = await async_main(
                ["-p", "任务", *_argv(tmp_path, fake, config)], stdout=out, stderr=err
            )
        assert code == 2
        assert "技能装载错误" in err.getvalue()
        assert "怎么验证做对了" in err.getvalue()


# --------------------------------------------------------------------------- #
# 六、接线细节
# --------------------------------------------------------------------------- #


class TestRuntimeRevalidation:
    """装载时校验过不代表运行时还成立——``load_skill`` 每次调用都重新校验目录。"""

    async def _agent_with_skills(self, workspace: Path, directory: Path) -> AgentHandle:
        agent = AgentHandle(
            id="root",
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=workspace)),
            model=cast(Any, None),
            tools=create_builtin_registry(),
        )
        wire_permissions(agent, workspace=workspace, readonly_roots=(directory,))
        wire_skills(agent, skills_dir=directory)
        return agent

    async def _call_load_skill(self, agent: AgentHandle, name: str) -> str:
        script = parse_replies([
            {"tool_calls": [{"id": "c1", "name": "load_skill", "arguments": {"name": name}}]},
            {"text": "完成"},
        ])
        with FakeModel(script) as fake:
            async with ChatCompletionsProvider(base_url=fake.base_url) as provider:
                agent.model = provider
                agent.add_user_message("任务")
                await run_agent(agent)
        return _tool_results(agent)[0].result.content

    async def test_directory_swapped_for_a_symlink_into_the_workspace_is_refused(
        self, tmp_path: Path
    ) -> None:
        """施工单点名的场景：配置目录在装载之后被换成指向工作区内的符号链接。"""
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        _write_skill(directory, "writing-tests")
        agent = await self._agent_with_skills(workspace, directory)

        inside = workspace / "inside-skills"
        _write_skill(inside, "writing-tests")
        shutil.rmtree(directory)
        directory.symlink_to(inside)

        content = await self._call_load_skill(agent, "writing-tests")
        assert "工作区" in content, "运行时必须重新校验，不能只信装载时的结论"

    async def test_permissions_loosened_after_wiring_are_refused(self, tmp_path: Path) -> None:
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        _write_skill(directory, "writing-tests")
        agent = await self._agent_with_skills(workspace, directory)

        os.chmod(directory, 0o755)
        content = await self._call_load_skill(agent, "writing-tests")
        assert "0700" in content


class TestSkillsConfig:
    def test_valid_dir_is_parsed(self, tmp_path: Path) -> None:
        config = load_config(config_path=_config(tmp_path, tmp_path / "skills"))
        assert config.skills_dir == tmp_path / "skills"

    @pytest.mark.parametrize(
        ("body", "needle"),
        [
            ("[skills]\nnope = 1\n", "未知字段"),
            ("[skills]\ndir = 3\n", "必须是非空字符串"),
            ("skills = 1\n", "必须是表"),
        ],
    )
    def test_bad_skills_section_is_rejected_loudly(
        self, tmp_path: Path, body: str, needle: str
    ) -> None:
        path = tmp_path / "config.toml"
        path.write_text(body, encoding="utf-8")
        with pytest.raises(ValueError, match=needle):
            load_config(config_path=path)

    def test_no_skills_section_means_default_directory(self, tmp_path: Path) -> None:
        path = tmp_path / "config.toml"
        path.write_text('model = "x"\n', encoding="utf-8")
        assert load_config(config_path=path).skills_dir is None


class TestAssemblyCompleteness:
    def test_create_agent_wires_sandbox_permissions_hooks_and_skills(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """内存入口（``create_agent``）也要把四样都装上——它与真实会话走的是同一条规矩。"""
        from meteor.app.cli import create_agent

        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        _write_skill(directory, "writing-tests")
        module = _module(tmp_path, monkeypatch)
        config = Config(
            hooks=(
                _entry(name="cfg-gate", entry=f"{module}:gate"),
            ),
            workspace=workspace,
            source_path=tmp_path / "config.toml",
            skills_dir=directory,
        )

        agent = create_agent(config, cast(Any, None))

        assert agent.hooks.names() == ("cfg-gate",)
        assert "load_skill" in agent.tools
        assert [section.name for section in agent.spec.system_sections][-1] == "skills"
        engine = agent.engine
        assert engine is not None, "判定器也要装"
        assert tuple(engine.readonly_roots) == (directory,)
        assert agent.sandbox is not None, "沙箱状态也要装（横幅报告的是实际生效的级别）"


class TestWiring:
    def test_default_directory_is_under_the_state_dir(self, tmp_path: Path) -> None:
        config = Config()
        assert resolve_skills_dir(config, state_dir=tmp_path) == (
            tmp_path / "skills"
        ).resolve()

    def test_config_directory_wins(self, tmp_path: Path) -> None:
        config = Config(skills_dir=tmp_path / "elsewhere")
        assert resolve_skills_dir(config, state_dir=tmp_path) == (
            tmp_path / "elsewhere"
        ).resolve()

    def test_wiring_twice_does_not_duplicate_the_index_or_the_tool(
        self, tmp_path: Path
    ) -> None:
        workspace, directory = _ws(tmp_path), _skills_dir(tmp_path)
        _write_skill(directory, "writing-tests")
        agent = AgentHandle(
            id="root",
            spec=AgentSpec(name="root", model="m", boundary=Boundary(workspace=workspace)),
            model=cast(Any, None),
            tools=create_builtin_registry(),
        )
        wire_skills(agent, skills_dir=directory)
        wire_skills(agent, skills_dir=directory)

        assert [s.name for s in agent.spec.system_sections].count("skills") == 1
        assert agent.tools.names().count("load_skill") == 1

    def test_load_skill_file_reports_unreadable_files(self, tmp_path: Path) -> None:
        directory = _skills_dir(tmp_path)
        path = directory / "binary.md"
        path.write_bytes(b"\xff\xfe\x00broken")
        with pytest.raises(SkillError):
            load_skill_file(path)
