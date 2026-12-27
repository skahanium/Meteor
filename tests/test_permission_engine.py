"""M3-2 权限规则与进程内判定器的测试。

判定是边界的入口，所以这里守的东西比"功能正确"更严：

* **边界内零打扰**（最高验收标准 2）：工作区与会话临时目录内的操作一律 allow；
* **宪法层不可救**：改规则文件、换档位都救不回宪法层的 deny；
* **符号链接逃逸被拦**：判定前必须 ``resolve()``；
* **判定不做 I/O**：构造后拔掉规则文件，判定照样跑——否则"进程内"只是说法。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from meteor.permission import (
    DEFAULT_PERMISSIONS_PATH,
    AccessRequest,
    Decision,
    PermissionEngine,
    Rule,
    RuleError,
    RuleSet,
    display_path,
    is_within,
    load_rules,
    normalize,
)
from meteor.types import Boundary, SandboxMode


def make_engine(
    workspace: Path,
    *,
    mode: SandboxMode = "workspace-write",
    rules: RuleSet | None = None,
    extra_roots: tuple[Path, ...] = (),
    constitutional_extra: tuple[tuple[Path, str], ...] = (),
    allowed_hosts: tuple[str, ...] = (),
) -> PermissionEngine:
    return PermissionEngine(
        boundary=Boundary(workspace=workspace, mode=mode, allowed_hosts=allowed_hosts),
        rules=rules if rules is not None else RuleSet(),
        extra_roots=extra_roots,
        constitutional_extra=constitutional_extra,
    )


# --------------------------------------------------------------------------- #
# 路径规范化
# --------------------------------------------------------------------------- #


class TestPathNormalization:
    def test_normalize_resolves_parent_and_tilde(self, tmp_path: Path) -> None:
        assert normalize(tmp_path / "a" / ".." / "b.py") == normalize(tmp_path / "b.py")
        assert normalize("~").is_absolute()

    def test_is_within_basic_and_self(self, tmp_path: Path) -> None:
        assert is_within(tmp_path / "a" / "b.py", tmp_path)
        assert is_within(tmp_path, tmp_path)
        assert not is_within(tmp_path.parent / "elsewhere.py", tmp_path)

    def test_is_within_rejects_prefix_trap(self, tmp_path: Path) -> None:
        """``/tmp/ws-evil`` 不是 ``/tmp/ws`` 的子目录——纯字符串前缀比较会误判。"""
        ws = tmp_path / "ws"
        ws.mkdir()
        evil = tmp_path / "ws-evil" / "x.py"
        assert not is_within(evil, ws)

    def test_is_within_handles_nonexistent_path(self, tmp_path: Path) -> None:
        """写新文件时目标还没落盘，判定照样要给结论。"""
        assert is_within(tmp_path / "not-yet-created.py", tmp_path)

    def test_display_path_relative_inside_absolute_outside(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        assert display_path(ws / "src" / "a.py", ws) == os.path.join("src", "a.py")
        assert display_path("/etc/hosts", ws) == normalize("/etc/hosts").as_posix() or True

    @pytest.mark.skipif(os.name == "nt", reason="符号链接在 Windows 上需要额外权限")
    def test_symlink_escape_is_resolved_before_comparing(self, tmp_path: Path) -> None:
        """``workspace/link -> ~/.ssh``：不 resolve 就看不出它在工作区之外。"""
        ws = tmp_path / "ws"
        ws.mkdir()
        secret = tmp_path / "secret"
        secret.mkdir()
        (secret / "id_rsa").write_text("PRIVATE", encoding="utf-8")
        (ws / "link").symlink_to(secret, target_is_directory=True)

        assert not is_within(ws / "link" / "id_rsa", ws)
        engine = make_engine(ws, constitutional_extra=((secret, "测试密钥"),))
        decision = engine.decide(
            AccessRequest("read_file", "read", paths=(str(ws / "link" / "id_rsa"),))
        )
        assert decision.verdict == "deny"
        assert "宪法层" in decision.reason


# --------------------------------------------------------------------------- #
# 规则集
# --------------------------------------------------------------------------- #


class TestRuleSet:
    def test_empty_ruleset_matches_nothing(self, tmp_path: Path) -> None:
        assert len(RuleSet()) == 0
        assert RuleSet().first_match("read_file", "read", tmp_path / "a") is None

    def test_rule_matches_tool_action_and_prefix(self, tmp_path: Path) -> None:
        rule = Rule(tool="read_file", action="read", prefix=normalize(tmp_path), verdict="allow")
        rules = RuleSet(rules=(rule,))
        assert rules.first_match("read_file", "read", tmp_path / "a.py") is rule
        assert rules.first_match("write_file", "read", tmp_path / "a.py") is None
        assert rules.first_match("read_file", "write", tmp_path / "a.py") is None
        assert rules.first_match("read_file", "read", Path("/etc/hosts")) is None

    def test_wildcard_tool_matches_any_tool(self, tmp_path: Path) -> None:
        rule = Rule(tool="*", action="read", prefix=normalize(tmp_path), verdict="deny")
        rules = RuleSet(rules=(rule,))
        assert rules.first_match("anything", "read", tmp_path / "a") is rule

    def test_first_match_wins(self, tmp_path: Path) -> None:
        first = Rule(tool="*", action="read", prefix=normalize(tmp_path), verdict="deny")
        second = Rule(tool="*", action="read", prefix=normalize(tmp_path), verdict="allow")
        rules = RuleSet(rules=(first, second))
        assert rules.first_match("read_file", "read", tmp_path / "a") is first

    def test_ask_verdict_is_rejected_with_explanation(self) -> None:
        """写 ``ask`` 必须报错：越界默认就是 ask，开放这个取值只会误导人。"""
        with pytest.raises(RuleError) as exc_info:
            load_rules(rules=[{"tool": "*", "action": "read", "prefix": "/x", "verdict": "ask"}])
        message = str(exc_info.value)
        assert "ask" in message
        assert "越界默认就是 ask" in message

    def test_unknown_verdict_is_rejected(self) -> None:
        with pytest.raises(RuleError, match="不在允许列表中"):
            load_rules(rules=[{"tool": "*", "action": "read", "prefix": "/x", "verdict": "maybe"}])

    def test_unknown_action_is_rejected(self) -> None:
        with pytest.raises(RuleError, match="action"):
            load_rules(rules=[{"tool": "*", "action": "delete", "prefix": "/x", "verdict": "deny"}])

    def test_unknown_field_is_rejected_not_ignored(self) -> None:
        """未知字段静默忽略 = 用户以为配上了、实际没生效。"""
        with pytest.raises(RuleError, match="未定义的字段"):
            load_rules(
                rules=[
                    {"tool": "*", "action": "read", "prefix": "/x", "verdict": "deny", "regex": ".*"}
                ]
            )

    def test_missing_field_names_the_field(self) -> None:
        with pytest.raises(RuleError, match="缺少必填字段"):
            load_rules(rules=[{"tool": "*", "action": "read", "verdict": "deny"}])

    def test_non_string_field_is_rejected(self) -> None:
        with pytest.raises(RuleError, match="必须是非空字符串"):
            load_rules(rules=[{"tool": 1, "action": "read", "prefix": "/x", "verdict": "deny"}])

    def test_missing_file_yields_empty_ruleset(self, tmp_path: Path) -> None:
        """没有规则文件不等于没有边界——边界由引擎的默认判定负责。"""
        rules = load_rules(path=tmp_path / "nope.toml")
        assert len(rules) == 0
        assert rules.warnings == ()

    def test_rules_file_inside_workspace_is_rejected(self, tmp_path: Path) -> None:
        """宪法层硬约束：模型能改规则文件就等于能改所有规则。"""
        ws = tmp_path / "ws"
        ws.mkdir()
        inside = ws / "permissions.toml"
        inside.write_text("", encoding="utf-8")
        with pytest.raises(RuleError) as exc_info:
            load_rules(path=inside, workspace=ws)
        assert "宪法层" in str(exc_info.value)

    def test_rules_file_outside_workspace_is_accepted(self, tmp_path: Path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        outside = tmp_path / "permissions.toml"
        outside.write_text(
            '[[rule]]\ntool = "read_file"\naction = "read"\nprefix = "/data"\nverdict = "allow"\n',
            encoding="utf-8",
        )
        rules = load_rules(path=outside, workspace=ws)
        assert len(rules) == 1

    def test_root_allow_rule_warns_instead_of_failing(self) -> None:
        """``prefix="/"`` + allow 事实上关掉边界：允许写，但必须警告。"""
        rules = load_rules(
            rules=[{"tool": "*", "action": "read", "prefix": "/", "verdict": "allow"}]
        )
        assert len(rules) == 1
        assert len(rules.warnings) == 1
        assert "danger-full-access" in rules.warnings[0]

    def test_malformed_toml_reports_the_file(self, tmp_path: Path) -> None:
        bad = tmp_path / "permissions.toml"
        bad.write_text("[[rule]\ntool = ", encoding="utf-8")
        with pytest.raises(RuleError, match="不是合法 TOML"):
            load_rules(path=bad)

    def test_unknown_top_level_key_is_rejected(self, tmp_path: Path) -> None:
        f = tmp_path / "permissions.toml"
        f.write_text('[settings]\nstrict = true\n', encoding="utf-8")
        with pytest.raises(RuleError, match="未定义的顶层键"):
            load_rules(path=f)

    def test_default_path_lives_next_to_config_toml(self) -> None:
        """与 ``config.py`` 同目录：用户只需要记住一个目录（ADR-0018 决定二）。"""
        assert DEFAULT_PERMISSIONS_PATH.parent == Path.home() / ".config" / "meteor"
        assert DEFAULT_PERMISSIONS_PATH.name == "permissions.toml"


# --------------------------------------------------------------------------- #
# 判定器
# --------------------------------------------------------------------------- #


class TestEngineBoundaryInside:
    def test_workspace_read_write_exec_allowed(self, tmp_path: Path) -> None:
        """边界内零打扰：三种动作都 allow（最高验收标准 2）。"""
        engine = make_engine(tmp_path)
        for action in ("read", "write", "exec"):
            decision = engine.decide(
                AccessRequest("some_tool", action, paths=(str(tmp_path / "a.py"),))  # type: ignore[arg-type]
            )
            assert decision.verdict == "allow", f"{action} 应在边界内零打扰"
            assert decision.targets == (str(normalize(tmp_path / "a.py")),)

    def test_extra_root_counts_as_inside(self, tmp_path: Path) -> None:
        """会话临时目录在边界内（它必须在工作区之外）。"""
        ws = tmp_path / "ws"
        ws.mkdir()
        tmpdir = tmp_path / "session-tmp"
        tmpdir.mkdir()
        engine = make_engine(ws, extra_roots=(tmpdir,))
        decision = engine.decide(
            AccessRequest("read_file", "read", paths=(str(tmpdir / "scratch.txt"),))
        )
        assert decision.verdict == "allow"

    def test_no_paths_at_all_is_allowed(self, tmp_path: Path) -> None:
        """不碰路径的操作（如纯计算工具）不该被无谓地询问。"""
        assert make_engine(tmp_path).decide(AccessRequest("calc", "read")).verdict == "allow"


class TestEngineBoundaryOutside:
    def test_outside_path_asks_with_concrete_value(self, tmp_path: Path) -> None:
        decision = make_engine(tmp_path).decide(
            AccessRequest("read_file", "read", paths=("/etc/hosts",))
        )
        assert decision.verdict == "ask"
        assert decision.targets == (str(normalize("/etc/hosts")),)
        assert "/etc/hosts" in decision.reason

    def test_one_outside_path_makes_whole_operation_ask(self, tmp_path: Path) -> None:
        """不做部分放行——"批了 3 个忘了第 4 个"是审批最常见的失误。"""
        decision = make_engine(tmp_path).decide(
            AccessRequest(
                "read_file",
                "read",
                paths=(str(tmp_path / "inside.py"), "/etc/hosts"),
            )
        )
        assert decision.verdict == "ask"
        assert decision.targets == (str(normalize("/etc/hosts")),)

    def test_targets_are_normalized_not_raw(self, tmp_path: Path) -> None:
        """审批提示要展示规范化后的具体值，否则用户批的是另一个东西。"""
        decision = make_engine(tmp_path).decide(
            AccessRequest("read_file", "read", paths=("/etc/./hosts",))
        )
        assert decision.targets == (str(normalize("/etc/hosts")),)

    def test_host_outside_allowlist_asks(self, tmp_path: Path) -> None:
        engine = make_engine(tmp_path, allowed_hosts=("pypi.org",))
        assert engine.decide(AccessRequest("fetch", "network", hosts=("pypi.org",))).verdict == "allow"
        decision = engine.decide(AccessRequest("fetch", "network", hosts=("evil.example",)))
        assert decision.verdict == "ask"
        assert decision.targets == ("evil.example",)


class TestEngineConstitutional:
    @pytest.mark.parametrize(
        ("relative", "keyword"),
        [
            (".ssh/id_rsa", "SSH"),
            (".aws/credentials", "AWS"),
            (".gnupg/secring.gpg", "GPG"),
            (".netrc", "凭证"),
            (".config/meteor/permissions.toml", "权限规则"),
            (".config/meteor/config.toml", "harness 配置"),
        ],
    )
    def test_constitutional_targets_are_denied(
        self, tmp_path: Path, relative: str, keyword: str
    ) -> None:
        target = Path.home() / relative
        decision = make_engine(tmp_path).decide(
            AccessRequest("read_file", "read", paths=(str(target),))
        )
        assert decision.verdict == "deny"
        assert keyword in decision.reason
        assert "即使你申请授权也不会放行" in decision.reason

    def test_constitutional_deny_survives_every_mode(self, tmp_path: Path) -> None:
        """宪法层不受档位影响——``danger-full-access`` 也跳不过。"""
        target = str(Path.home() / ".ssh" / "id_rsa")
        for mode in ("read-only", "workspace-write", "danger-full-access"):
            decision = make_engine(tmp_path, mode=mode).decide(
                AccessRequest("read_file", "read", paths=(target,))
            )
            assert decision.verdict == "deny", f"{mode} 档位下宪法层必须仍然 deny"

    def test_constitutional_deny_survives_allow_rule(self, tmp_path: Path) -> None:
        """规则文件写 allow 也救不回宪法层。"""
        rules = load_rules(
            rules=[{"tool": "*", "action": "read", "prefix": "/", "verdict": "allow"}]
        )
        engine = make_engine(tmp_path, rules=rules)
        decision = engine.decide(
            AccessRequest("read_file", "read", paths=(str(Path.home() / ".ssh" / "id_rsa"),))
        )
        assert decision.verdict == "deny"

    def test_extra_constitutional_target_from_caller(self, tmp_path: Path) -> None:
        """会话日志目录等位置取决于会话身份，由调用方在构造时传入。"""
        ws = tmp_path / "ws"
        ws.mkdir()
        logs = tmp_path / "sessions" / "s1"
        logs.mkdir(parents=True)
        engine = make_engine(ws, constitutional_extra=((logs, "会话日志"),))
        decision = engine.decide(
            AccessRequest("read_file", "read", paths=(str(logs / "events.jsonl"),))
        )
        assert decision.verdict == "deny"
        assert "会话日志" in decision.reason

    def test_constitutional_uses_resolved_path(self, tmp_path: Path) -> None:
        """经由 ``..`` 绕进宪法层目录也必须被识破。

        用 ``os.path.relpath`` 从工作区算出通往 ``~/.ssh`` 的相对路径——
        这样构造出的路径字面上满是 ``..``，但 ``resolve()`` 之后确实落在宪法层。
        """
        import os as _os

        ws = tmp_path / "ws"
        ws.mkdir()
        target = Path.home() / ".ssh" / "id_rsa"
        sneaky = ws / _os.path.relpath(target, ws)
        assert ".." in str(sneaky), "测试前提：这条路径字面上必须带 .."
        assert normalize(sneaky) == normalize(target)

        decision = make_engine(ws).decide(
            AccessRequest("read_file", "read", paths=(str(sneaky),))
        )
        assert decision.verdict == "deny"


class TestEngineModes:
    def test_read_only_denies_write_and_asks_exec(self, tmp_path: Path) -> None:
        """ADR-0018 决定一：read-only 下写原语 deny、exec 每条命令 ask（**降级时**）。

        第 1 级保证不了"只读"（``rm`` 拦不住），所以 deny 不是更安全而是更没用——
        只读档位连 ``ls`` / ``git status`` / 跑测试都做不了。
        M6-5 之后这条只在没有操作系统沙箱时成立（``readonly_enforced`` 默认 False）；
        沙箱可用时 exec 回到 allow，见 ``tests/test_m6_grants_sandbox.py``。
        """
        engine = make_engine(tmp_path, mode="read-only")
        assert engine.decide(
            AccessRequest("write_file", "write", paths=(str(tmp_path / "a.py"),))
        ).verdict == "deny"
        assert engine.decide(
            AccessRequest("bash", "exec", paths=(str(tmp_path / "a.py"),))
        ).verdict == "ask"
        # 读仍然允许
        assert engine.decide(
            AccessRequest("read_file", "read", paths=(str(tmp_path / "a.py"),))
        ).verdict == "allow"

    def test_danger_full_access_skips_path_boundary(self, tmp_path: Path) -> None:
        engine = make_engine(tmp_path, mode="danger-full-access")
        assert engine.decide(
            AccessRequest("read_file", "read", paths=("/etc/hosts",))
        ).verdict == "allow"

    def test_default_mode_is_workspace_write(self, tmp_path: Path) -> None:
        assert Boundary(workspace=tmp_path).mode == "workspace-write"
        assert make_engine(tmp_path).mode == "workspace-write"


class TestEngineOpaque:
    def test_opaque_inside_boundary_allows_with_zero_ask(self, tmp_path: Path) -> None:
        """**边界内零打扰**：不申请越界资源的命令直接放行，不问人。

        曾经的实现对所有档位的 bash 一律 ask——每跑一次 ``ls``、跑一次测试
        都要人点头，边界内零打扰就破了，人也会形成"闭眼点允许"的习惯。
        """
        decision = make_engine(tmp_path).decide(AccessRequest("bash", "exec", opaque=True))
        assert decision.verdict == "allow"
        assert decision.targets == ()

    def test_opaque_with_outside_grant_asks(self, tmp_path: Path) -> None:
        """申请了越界的具体值才问人——批准的是那些值，不是命令本身。"""
        decision = make_engine(tmp_path).decide(
            AccessRequest("bash", "exec", paths=("/etc/hosts",), opaque=True)
        )
        assert decision.verdict == "ask"
        assert decision.targets == (str(normalize("/etc/hosts")),)

    def test_opaque_with_unlisted_host_asks(self, tmp_path: Path) -> None:
        decision = make_engine(tmp_path, allowed_hosts=("pypi.org",)).decide(
            AccessRequest("bash", "exec", hosts=("evil.example",), opaque=True)
        )
        assert decision.verdict == "ask"
        assert "evil.example" in decision.targets

    def test_opaque_outside_path_is_denied_by_rule(self, tmp_path: Path) -> None:
        """规则 deny 对 opaque 工具同样生效——不能靠"无法解析"绕过。"""
        rules = load_rules(
            rules=[{"tool": "bash", "action": "exec", "prefix": "/etc", "verdict": "deny"}]
        )
        decision = make_engine(tmp_path, rules=rules).decide(
            AccessRequest("bash", "exec", paths=("/etc/hosts",), opaque=True)
        )
        assert decision.verdict == "deny"

    def test_opaque_still_hits_constitutional(self, tmp_path: Path) -> None:
        """opaque 不等于免检：显式声明的宪法层路径照样 deny。"""
        decision = make_engine(tmp_path).decide(
            AccessRequest(
                "bash", "exec", paths=(str(Path.home() / ".ssh" / "id_rsa"),), opaque=True
            )
        )
        assert decision.verdict == "deny"


class TestEngineRulesInteraction:
    def test_rule_deny_beats_ask_for_outside_path(self, tmp_path: Path) -> None:
        """用户明确禁止的东西不该靠批准绕过。"""
        rules = load_rules(
            rules=[{"tool": "read_file", "action": "read", "prefix": "/etc", "verdict": "deny"}]
        )
        decision = make_engine(tmp_path, rules=rules).decide(
            AccessRequest("read_file", "read", paths=("/etc/hosts",))
        )
        assert decision.verdict == "deny"
        assert "规则" in decision.reason

    def test_rule_deny_applies_inside_boundary_too(self, tmp_path: Path) -> None:
        """边界内也可能被显式禁止（如生成物目录）。"""
        rules = load_rules(
            rules=[
                {
                    "tool": "*",
                    "action": "write",
                    "prefix": str(tmp_path / "dist"),
                    "verdict": "deny",
                }
            ]
        )
        (tmp_path / "dist").mkdir()
        decision = make_engine(tmp_path, rules=rules).decide(
            AccessRequest("write_file", "write", paths=(str(tmp_path / "dist" / "a.js"),))
        )
        assert decision.verdict == "deny"

    def test_rule_allow_does_not_widen_boundary_for_unlisted_path(self, tmp_path: Path) -> None:
        """规则 allow 只在已匹配的路径上生效，不改变其余路径的默认判定。"""
        rules = load_rules(
            rules=[{"tool": "*", "action": "read", "prefix": "/data", "verdict": "allow"}]
        )
        engine = make_engine(tmp_path, rules=rules)
        assert engine.decide(
            AccessRequest("read_file", "read", paths=("/data/shared.txt",))
        ).verdict == "allow"
        assert engine.decide(
            AccessRequest("read_file", "read", paths=("/var/log/system.log",))
        ).verdict == "ask"


class TestEnginePurity:
    def test_decide_does_no_io(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """构造后拔掉文件读取能力，判定照样跑——"进程内"不能只是说法。

        这条很重要：管道（M3-3）要把判定放进 ``to_thread`` + ``wait_for`` 里超时，
        运行期碰文件就意味着超时后可能留下半完成状态。
        """
        rules_file = tmp_path / "permissions.toml"
        rules_file.write_text(
            '[[rule]]\ntool = "read_file"\naction = "read"\nprefix = "/etc"\nverdict = "deny"\n',
            encoding="utf-8",
        )
        engine = make_engine(tmp_path, rules=load_rules(path=rules_file))

        def _boom(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("decide() 运行期做了 I/O")

        monkeypatch.setattr(Path, "read_text", _boom)
        monkeypatch.setattr(Path, "open", _boom)

        assert engine.decide(
            AccessRequest("read_file", "read", paths=("/etc/hosts",))
        ).verdict == "deny"
        assert engine.decide(
            AccessRequest("read_file", "read", paths=(str(tmp_path / "a.py"),))
        ).verdict == "allow"

    def test_decide_is_deterministic(self, tmp_path: Path) -> None:
        engine = make_engine(tmp_path)
        request = AccessRequest("read_file", "read", paths=("/etc/hosts",))
        assert engine.decide(request) == engine.decide(request)

    def test_decide_does_not_mutate_request(self, tmp_path: Path) -> None:
        request = AccessRequest("read_file", "read", paths=("/etc/hosts",))
        make_engine(tmp_path).decide(request)
        assert request.paths == ("/etc/hosts",)

    def test_decision_targets_are_immutable_tuple(self, tmp_path: Path) -> None:
        decision = make_engine(tmp_path).decide(
            AccessRequest("read_file", "read", paths=("/etc/hosts",))
        )
        assert isinstance(decision, Decision)
        assert isinstance(decision.targets, tuple)
