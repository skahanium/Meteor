"""权限规则集：三个维度，从 TOML 读取（ADR-0018 决定二）。

规则是宪法层的延伸，所以它**必须好读**——只有三个维度，没有正则、glob、表达式：

```toml
[[rule]]
tool = "read_file"      # 工具名（也可写 "*" 表示所有工具）
action = "read"         # read | write | exec | network | unknown
prefix = "/data/shared" # 绝对路径目录前缀（比较前会 resolve）
verdict = "allow"       # 只接受 allow / deny
```

三条硬纪律：

* **``verdict`` 只接受 ``allow`` / ``deny``**：写 ``ask`` 直接报错。越界默认就是 ask，
  开放这个取值只会让人误以为"配了 ask 就会问"，而边界内的操作本来就不问；
* **规则永远不能豁免宪法层**：宪法层硬编码在 ``engine.py`` 里，规则文件写什么都影响不了它；
* **规则文件不得落在工作区之内**：能改规则文件就等于能改所有规则，
  边界必须是模型够不到的东西来执行（照抄 ``session.py`` 的做法）。

``prefix = "/"`` + ``allow`` 这类"事实上关掉边界"的规则**允许写**但会产生醒目警告——
``danger-full-access`` 本来就是合法档位，诚实提示比禁止更符合原则 3。
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from meteor.permission.paths import is_within, normalize

__all__ = [
    "DEFAULT_PERMISSIONS_PATH",
    "RuleError",
    "Rule",
    "RuleSet",
    "load_rules",
]

#: 规则文件默认位置：与 ``config.py`` 的 ``DEFAULT_CONFIG_PATH`` 同目录、同一套解析方式。
DEFAULT_PERMISSIONS_PATH = Path.home() / ".config" / "meteor" / "permissions.toml"

#: 规则允许的动作维度（与 ``types.AccessAction`` 对齐）。
_ACTIONS = ("read", "write", "exec", "network", "unknown")
#: 规则允许的结论维度——**故意不含 ask**（越界默认就是 ask，无需配置）。
_VERDICTS = ("allow", "deny")
#: 规则允许的字段名（严格契约：未知字段一律报错，不静默忽略）。
_FIELDS = ("tool", "action", "prefix", "verdict")


class RuleError(ValueError):
    """规则文件无法使用（位置非法、字段未知、取值非法）。"""


@dataclass(frozen=True)
class Rule:
    """一条权限规则：工具名 + 动作 + 路径前缀 → 结论。"""

    tool: str
    action: str
    prefix: Path
    verdict: str

    def matches(self, tool_name: str, action: str, path: Path) -> bool:
        """判断这条规则是否适用于某个具体操作。

        ``tool`` 为 ``"*"`` 时匹配所有工具；``path`` 比较前必须已规范化。
        """
        if self.tool != "*" and self.tool != tool_name:
            return False
        if self.action != action:
            return False
        return is_within(path, self.prefix)


@dataclass(frozen=True)
class RuleSet:
    """一组规则，按书写顺序匹配（先匹配到者胜）。"""

    rules: tuple[Rule, ...] = ()
    #: 构造时收集的警告（如"这条规则事实上关掉了边界"），供启动提示读取。
    warnings: tuple[str, ...] = ()

    def first_match(self, tool_name: str, action: str, path: Path) -> Rule | None:
        """返回第一条适用的规则；都不适用时返回 ``None``（交回引擎按默认边界判定）。"""
        for rule in self.rules:
            if rule.matches(tool_name, action, path):
                return rule
        return None

    def __len__(self) -> int:
        return len(self.rules)


def _rule_from_table(table: Mapping[str, Any], index: int) -> Rule:
    """把一个 ``[[rule]]`` 表解析成 ``Rule``，严格校验每个字段。"""
    where = f"第 {index} 条规则"
    unknown = set(table) - set(_FIELDS)
    if unknown:
        raise RuleError(
            f"{where} 出现未定义的字段：{'、'.join(sorted(unknown))}"
            + f"（规则只支持 {'、'.join(_FIELDS)} 四个维度）"
        )
    missing = [name for name in _FIELDS if name not in table]
    if missing:
        raise RuleError(f"{where} 缺少必填字段：{'、'.join(missing)}")

    for name in _FIELDS:
        if not isinstance(table[name], str) or not table[name].strip():
            raise RuleError(
                f"{where} 的字段 {name!r} 必须是非空字符串，实际为 {table[name]!r}"
            )

    action = str(table["action"])
    if action not in _ACTIONS:
        raise RuleError(
            f"{where} 的 action 取值 {action!r} 不在允许列表中：{'、'.join(_ACTIONS)}"
        )

    verdict = str(table["verdict"])
    if verdict == "ask":
        raise RuleError(
            f"{where} 的 verdict 不能写 'ask'：越界默认就是 ask，无需配置。"
            + "规则只用来表达'永远允许'（allow）或'永远禁止'（deny）。"
        )
    if verdict not in _VERDICTS:
        raise RuleError(
            f"{where} 的 verdict 取值 {verdict!r} 不在允许列表中：{'、'.join(_VERDICTS)}"
        )

    raw_prefix = str(table["prefix"])
    # prefix 必须是绝对路径：相对路径会按**进程 cwd** 解析，
    # 而 cwd 与工作区未必相同——规则就会在不知情的情况下指向别处。
    # （与"相对路径按 cwd 解析"是同一类缺陷，这里在规则加载处直接拒绝。）
    if not Path(raw_prefix).expanduser().is_absolute():
        raise RuleError(
            f"{where} 的 prefix 必须是绝对路径，实际为 {raw_prefix!r}。"
            + "相对路径会按进程当前目录解析，可能指向你没打算保护/放行的地方。"
        )

    prefix = normalize(raw_prefix)
    return Rule(tool=str(table["tool"]), action=action, prefix=prefix, verdict=verdict)


def _warn_if_disables_boundary(rule: Rule) -> str | None:
    """根目录级别的 allow 事实上关掉了边界——允许写，但必须警告。"""
    if rule.verdict == "allow" and rule.prefix == normalize("/"):
        return (
            f"规则 tool={rule.tool!r} action={rule.action!r} prefix='/' verdict='allow' "
            "事实上关掉了该动作的路径边界（等同于 danger-full-access）。"
            "如果你确实想要这个效果，请确认工作区之外没有需要保护的内容。"
        )
    return None


def load_rules(
    *,
    path: Path | None = None,
    workspace: Path | None = None,
    rules: Iterable[Mapping[str, Any]] | None = None,
) -> RuleSet:
    """加载规则集。

    Args:
        path: 规则文件路径；缺省用 ``DEFAULT_PERMISSIONS_PATH``。**文件不存在时返回空规则集**
            （边界由引擎的默认判定负责，不是"没有规则就没有边界"）。
        workspace: 工作区目录；规则文件落在其内时抛 ``RuleError``（宪法层硬约束）。
        rules: 直接给出规则表（测试与程序内构造用），与 ``path`` 互斥。

    Raises:
        RuleError: 规则文件在工作区之内、字段未知、取值非法、顶层结构不对。
    """
    if rules is not None:
        return _build(rules)

    target = path if path is not None else DEFAULT_PERMISSIONS_PATH
    if workspace is not None:
        _ensure_outside_workspace(target, workspace)
    if not target.exists():
        return RuleSet()

    try:
        raw = tomllib.loads(target.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise RuleError(f"规则文件 {target} 不是合法 TOML：{exc}") from exc
    except OSError as exc:
        raise RuleError(f"规则文件 {target} 无法读取：{exc}") from exc

    if not isinstance(raw, dict):
        raise RuleError(f"规则文件 {target} 顶层必须是表")
    unknown_top = set(raw) - {"rule"}
    if unknown_top:
        raise RuleError(
            f"规则文件 {target} 出现未定义的顶层键：{'、'.join(sorted(unknown_top))}（只支持 rule）"
        )

    tables = raw.get("rule", [])
    if not isinstance(tables, list):
        raise RuleError(f"规则文件 {target} 的 'rule' 必须是表数组（写成 [[rule]]）")
    for index, table in enumerate(tables, start=1):
        if not isinstance(table, dict):
            raise RuleError(f"规则文件 {target} 的第 {index} 条规则必须是表")
    return _build(tables)


def _build(tables: Iterable[Mapping[str, Any]]) -> RuleSet:
    parsed: list[Rule] = []
    warnings: list[str] = []
    for index, table in enumerate(tables, start=1):
        rule = _rule_from_table(table, index)
        parsed.append(rule)
        warning = _warn_if_disables_boundary(rule)
        if warning is not None:
            warnings.append(warning)
    return RuleSet(rules=tuple(parsed), warnings=tuple(warnings))


def _ensure_outside_workspace(path: Path, workspace: Path) -> None:
    """硬约束：规则文件不得落在工作区之内。

    能力边界写明"边界必须由模型够不到的东西来执行"。规则文件进了工作区，
    模型就能改掉所有规则，边界只是装饰——所以这里主动校验并拒绝，
    做法与 ``session.py`` 的同名函数一致（不另写一套）。
    """
    resolved = normalize(path)
    if is_within(resolved, workspace):
        raise RuleError(
            f"规则文件 {resolved} 位于工作区 {normalize(workspace)} 之内——"
            + "权限规则属于宪法层，必须放在模型够不到的工作区之外。"
            + "请把 permissions.toml 移到 ~/.config/meteor/ 下。"
        )
