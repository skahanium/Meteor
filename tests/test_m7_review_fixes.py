"""M7-16 收尾审视的回归用例（**只装收尾这一轮新发现的**）。

M7-16 是审计步：把结论回写进长期文档、删掉 `notes/`。这一轮发现的问题大多不是代码 bug，
而是**文档与代码 / 文档与文档漂移**——它们和 M6-13 的"守卫条数会静默漂移"是同一类，
所以用元测试守住：

* **事件字典漏了 `worktree`**（M7-8 就有了，直到收尾才发现）→ 逐个核对 `types.py` 里的
  `event_type` 都出现在 `docs/40-reference/events.md`；
* **四篇 ADR 的状态**会与 `decisions/README.md` 的状态列漂移（0023 / 0025 / 0026 收尾时还是
  "草稿"）→ 逐篇核对文件头与索引一致，且 M7 的四篇都是"已定稿"；
* **原理 09** 收尾时仍是草稿、concepts README 还挂着草稿注记 → 核对状态；
* **七篇被 M7 修订的 ADR** 要有标题下的修订留痕（日期 + 原因）；
* **长期文档回写**（调试指南的委派 / L2 / TUI 三节、配置项参考的"M7 没有新增配置项"、
  测试指南的四张矩阵）会被后来的人删掉 → 核对它们还在；
* **文档不能链接到已删除的短期文档**（收尾删了 `notes/m7/`，三处 ADR 引用会断链）；
* **ADR-0023 的区间口径与它自己的表格一致**（收尾时正文写「未命中 +51%～+99%」，
  而表格里 T2 是 +101.8%——同一个错数被抄进了五篇文档）；
* **事件字典的字段表不能被删**（原先只查 `event_type` 名字出现过，删掉整张字段表也过）；
* **修订留痕要带日期**（原先只查 `M7-` 出现）；
* **设计总览的目录树里列的模块必须真实存在**（原先只查名字在文件里出现过）。

每一条都对应本轮的一次真实修复；它们不测产品行为，只测"文档说的和代码做的一致"。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
DOCS = REPO_ROOT / "docs"
DECISIONS = DOCS / "20-design" / "decisions"

#: M7 定稿的四篇 ADR。
M7_ADRS: tuple[str, ...] = (
    "0023-agent-tree-and-delegation.md",
    "0024-write-isolation.md",
    "0025-tui-frontend.md",
    "0026-self-built-tools-l2.md",
)

#: M7 修订过、必须留痕的七篇 ADR。
REVISED_ADRS: tuple[str, ...] = (
    "0004-multi-agent-first-class.md",
    "0005-self-built-tools.md",
    "0007-sandbox-stages.md",
    "0011-frontend-architecture.md",
    "0016-core-tool-surface.md",
    "0018-permission-and-approval.md",
    "0019-retry-fallback-budget.md",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _overview_tree_modules() -> list[str]:
    """设计总览里那段目录树代码块中出现的 ``*.py`` 模块名。"""
    text = _read(DOCS / "20-design" / "overview.md")
    block = next((item for item in text.split("```") if "src/meteor" in item), "")
    listed = sorted(set(re.findall(r"^\s+([A-Za-z0-9_]+\.py)\b", block, re.MULTILINE)))
    assert listed, "没从设计总览里解析出目录树的模块行——格式变了"
    return listed


def _status_line(path: Path) -> str:
    """ADR 文件头里 `> 状态：…` 那一行。"""
    for line in _read(path).splitlines()[:12]:
        if line.startswith("> 状态："):
            return line
    raise AssertionError(f"{path.name} 没有 `> 状态：` 行")


def _event_classes() -> dict[str, tuple[str, tuple[str, ...]]]:
    """``event_type`` →（类名, 该类自己声明的字段名）。

    只看 dataclass 体里的 ``AnnAssign``（``event_type`` 是 ClassVar，不算字段）。
    """
    tree = ast.parse(_read(REPO_ROOT / "src" / "meteor" / "types.py"))
    mapping: dict[str, tuple[str, tuple[str, ...]]] = {}
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        event_type = ""
        fields: list[str] = []
        for stmt in node.body:
            if not isinstance(stmt, ast.AnnAssign) or not isinstance(stmt.target, ast.Name):
                continue
            name = stmt.target.id
            if name == "event_type":
                if isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
                    event_type = stmt.value.value
            else:
                fields.append(name)
        if event_type:
            mapping[event_type] = (node.name, tuple(fields))
    return mapping


def _event_sections() -> dict[str, str]:
    """``类名`` → 它在事件字典里那一节的正文（没有专节的不在表里）。"""
    text = _read(DOCS / "40-reference" / "events.md")
    sections: dict[str, str] = {}
    current = ""
    buffer: list[str] = []
    for line in text.splitlines():
        heading = re.match(r"### `(\w+Event)`", line)
        if heading:
            if current:
                sections[current] = "\n".join(buffer)
            current = heading.group(1)
            buffer = []
        elif line.startswith("## ") and current:
            sections[current] = "\n".join(buffer)
            current = ""
            buffer = []
        elif current:
            buffer.append(line)
    if current:
        sections[current] = "\n".join(buffer)
    return sections


class TestEventDictionaryCoversEveryEventType:
    def test_every_event_type_is_documented(self) -> None:
        events = sorted(_event_classes())
        assert events, "types.py 里没解析出任何 event_type——解析方式或文件变了"
        doc = _read(DOCS / "40-reference" / "events.md")
        missing = [name for name in events if f"`{name}`" not in doc]
        # 收尾时漏的是 `worktree`（M7-8 就有）。
        assert not missing, f"事件字典漏了：{missing}"

    def test_documented_sections_list_every_field(self) -> None:
        """有专节的事件，那一节必须把 dataclass 的**每个字段**都写出来。

        只查"名字出现过"守不住字段表被删——收尾补的 `worktree` 一节要是整张表被删，
        上一条测试照样过。
        """
        sections = _event_sections()
        assert "WorktreeEvent" in sections, "事件字典缺 `WorktreeEvent` 专节"
        problems: list[str] = []
        for event_type, (class_name, fields) in _event_classes().items():
            body = sections.get(class_name)
            if body is None:
                continue  # 只有总表一行的事件（turn_started 等）不要求专节
            for field in fields:
                if f"`{field}`" not in body:
                    problems.append(f"{class_name}.{field}（{event_type}）")
        assert not problems, f"事件字典的字段表漏了：{problems}"


class TestAdrStatusDoesNotDrift:
    @pytest.mark.parametrize("name", M7_ADRS)
    def test_m7_adrs_are_finalized(self, name: str) -> None:
        assert "已定稿" in _status_line(DECISIONS / name), f"{name} 还没定稿"
        assert "草稿" not in _status_line(DECISIONS / name)

    def test_index_matches_every_adr_header(self) -> None:
        index = _read(DECISIONS / "README.md")
        for path in sorted(DECISIONS.glob("0*.md")):
            if path.name == "README.md":
                continue
            number = path.name.split("-", 1)[0]
            row = next(
                (line for line in index.splitlines() if line.startswith(f"| [{number}]")),
                None,
            )
            assert row is not None, f"decisions/README.md 缺 {number} 这一行"
            header = _status_line(path)
            finalized = "已定稿" in header
            assert ("已定稿" in row) is finalized, (
                f"{path.name} 文件头写 {header.strip()!r}，索引写 {row.strip()!r}"
            )

    @pytest.mark.parametrize("name", REVISED_ADRS)
    def test_revised_adrs_carry_an_m7_revision_note(self, name: str) -> None:
        """标题下的修订留痕必须**同一行里既有 `M7-x` 又有日期**（只写 `M7-1` 不算）。"""
        head_lines = _read(DECISIONS / name).splitlines()[:30]
        dated = [
            line
            for line in head_lines
            if "M7-" in line and re.search(r"20\d\d-\d\d-\d\d", line)
        ]
        assert dated, f"{name} 标题下没有带日期的 M7 修订留痕（日期 + 原因）"


class TestConceptDocIsFinalized:
    def test_concept_09_is_finalized(self) -> None:
        text = _read(DOCS / "10-concepts" / "09-multi-agent.md")
        assert "状态：已定稿" in text
        assert "状态：草稿" not in text

    def test_concepts_index_has_no_draft_note_for_09(self) -> None:
        index = _read(DOCS / "10-concepts" / "README.md")
        row = next(line for line in index.splitlines() if line.startswith("| 09 |"))
        assert "草稿" not in row


class TestLongTermDocsKeepTheM7WriteBack:
    def test_debugging_guide_has_the_three_m7_sections(self) -> None:
        text = _read(DOCS / "30-guide" / "debugging.md")
        for heading in ("查委派与子智能体问题", "查自造工具（L2）问题", "查 TUI 与待批准队列问题"):
            assert heading in text, f"调试指南缺「{heading}」一节"

    def test_config_reference_states_m7_added_no_keys(self) -> None:
        text = _read(DOCS / "40-reference" / "config.md")
        assert "M7 没有新增配置项" in text

    def test_testing_guide_has_the_four_matrices(self) -> None:
        text = _read(DOCS / "30-guide" / "testing.md")
        for heading in ("矩阵一 · 委派", "矩阵二 · 写隔离", "矩阵三 · 审批", "矩阵四 · 取消"):
            assert heading in text, f"测试指南缺「{heading}」"

    def test_overview_tree_lists_the_m7_modules(self) -> None:
        """M7 的四个模块必须**出现在目录树里**（不是只在模块表里被提到）。"""
        listed = _overview_tree_modules()
        for module in ("self_built.py", "worktrees.py", "worktree_tool.py", "delegation_experiment.py"):
            assert module in listed, f"设计总览的目录树缺 {module}"

    def test_every_module_in_the_overview_tree_exists(self) -> None:
        """目录树里出现的每个 ``*.py`` 都必须在 ``src/meteor/`` 下真实存在。"""
        listed = _overview_tree_modules()
        existing = {path.name for path in (REPO_ROOT / "src" / "meteor").rglob("*.py")}
        missing = [name for name in listed if name not in existing]
        assert not missing, f"目录树列了不存在的模块：{missing}"


class TestNoLinksIntoDeletedShortTermDocs:
    def test_docs_do_not_link_into_notes_m7(self) -> None:
        """收尾删掉 `notes/m7/` 之后，docs 里不能再有指向它的**链接**。

        文字里提到"随 `notes/m7/` 删除"是允许的（那是如实说明），但真正的 Markdown 链接
        （方括号文字 + 圆括号里的 `notes/m7/…` 路径）会断链。
        """
        scanned = (
            list(DOCS.rglob("*.md"))
            + list((REPO_ROOT / "src").rglob("*.py"))
            + list((REPO_ROOT / "tests").rglob("*.py"))
            + [REPO_ROOT / "README.md"]
        )
        offenders: list[str] = []
        for path in scanned:
            if not path.is_file():
                continue
            for match in re.finditer(r"\[[^\]]*\]\(([^)]+)\)", _read(path)):
                target = match.group(1)
                if "notes/m7" in target:
                    offenders.append(f"{path.relative_to(REPO_ROOT)}: {target}")
        assert not offenders, f"还有指向已删除短期文档的链接：{offenders}"


class TestDocumentedRangesMatchTheTable:
    """正文里的「+X%～+Y%」必须等于同一篇表格里各任务百分比取整后的最小 / 最大值。

    收尾时正文写「未命中 +51%～+99%」，而表格里 T2 是 +101.8%——错数被抄进了五篇文档。
    """

    def test_ranges_match_the_table_cells(self) -> None:
        text = _read(DECISIONS / "0023-agent-tree-and-delegation.md")
        totals: list[float] = []
        uncached: list[float] = []
        for line in text.splitlines():
            if not line.startswith("| T"):
                continue
            percentages = [float(value) for value in re.findall(r"（\+([\d.]+)%）", line)]
            if len(percentages) >= 2:
                totals.append(percentages[0])
                uncached.append(percentages[1])
        assert len(totals) == 3, f"没从 ADR-0023 的表格里解析出三行任务：{totals}"

        def half_up(value: float) -> int:
            return int(value + 0.5)

        expected = {
            "总量口径": (half_up(min(totals)), half_up(max(totals))),
            "未命中": (half_up(min(uncached)), half_up(max(uncached))),
        }
        for label, (low, high) in expected.items():
            line = next(
                (item for item in text.splitlines() if label in item and "～" in item),
                None,
            )
            assert line is not None, f"ADR-0023 正文里没找到「{label}」的区间句"
            # 同一行里可能先出现另一个口径的区间——只取**标签之后**的那一个。
            found = re.search(r"\+(\d+)%～\+(\d+)%", line[line.index(label) :])
            assert found is not None, f"没解析出区间：{line!r}"
            assert (int(found.group(1)), int(found.group(2))) == (low, high), (
                f"{label} 区间写 +{found.group(1)}%～+{found.group(2)}%，"
                f"表格算出来是 +{low}%～+{high}%"
            )
