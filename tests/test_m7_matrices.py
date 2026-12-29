"""M7 四张矩阵的元测试：**矩阵与代码不漂移**。

`docs/30-guide/testing.md` 的「M7 四张矩阵（委派 / 写隔离 / 审批 / 取消）」一节是
**可执行的文档**——每格声明一个独立用例。本测试解析那四张表并逐条核对：

1. 四张矩阵都在（委派 / 写隔离 / 审批 / 取消）；
2. 每张矩阵都有足够的格子，且**每格都写了用例**;
3. **同一张矩阵内用例不重复**（每格一个独立用例；跨矩阵允许复用——同一个用例可以同时是
   两条不同性质的证据，例如"委派中父取消"既属委派矩阵也属取消矩阵);
4. 每个用例在对应测试文件里**真实存在**（AST 核对类名与函数名，不导入测试模块，
   所以不会触发任何副作用）。

这与"架构守卫条数与 `development.md` 一致"是同一类守卫：文档说的和代码做的必须对得上。
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
TESTING_DOC = REPO_ROOT / "docs" / "30-guide" / "testing.md"

#: 矩阵所在的小节标题（缺了就是文档被删/改名——测试要变红）。
SECTION_HEADING = "## M7 四张矩阵"

#: 四张矩阵的小节标题前缀。
EXPECTED_MATRICES: tuple[str, ...] = (
    "矩阵一 · 委派",
    "矩阵二 · 写隔离",
    "矩阵三 · 审批",
    "矩阵四 · 取消",
)

#: 每张矩阵至少这么多格（防止矩阵被悄悄削成"意思一下"）。
MIN_CELLS_PER_MATRIX = 10

#: 每格用例的写法：`tests/xxx.py::类名::函数名`（参数化用例写基名）。
_TEST_ID = re.compile(r"`(tests/[^`]+::[^`]+)`")


@dataclass(frozen=True)
class Cell:
    """矩阵的一格。"""

    matrix: str
    cell_id: str
    scenario: str
    expectation: str
    test_id: str


def _section_text() -> str:
    text = TESTING_DOC.read_text(encoding="utf-8")
    start = text.index(SECTION_HEADING)
    rest = text[start + len(SECTION_HEADING) :]
    end = rest.find("\n## ")
    return rest if end == -1 else rest[:end]


def _parse_cells() -> list[Cell]:
    """把四张表解析成格子（表头与分隔行没有用例引用，自然被跳过）。"""
    cells: list[Cell] = []
    matrix = ""
    for line in _section_text().splitlines():
        if line.startswith("### "):
            matrix = line[4:].strip()
            continue
        if not matrix or not line.startswith("|"):
            continue
        columns = [column.strip() for column in line.strip().strip("|").split("|")]
        if len(columns) < 4:
            continue
        match = _TEST_ID.search(columns[-1])
        if match is None:
            continue
        cells.append(
            Cell(
                matrix=matrix,
                cell_id=columns[0],
                scenario=columns[1],
                expectation=columns[2],
                test_id=match.group(1),
            )
        )
    return cells


def _normalize(test_id: str) -> str:
    """去掉参数化后缀（``test_x[a]`` 与 ``test_x[b]`` 是同一个函数）。"""
    return "::".join(part.split("[", 1)[0] for part in test_id.split("::"))


def _test_exists(test_id: str) -> bool:
    """用例是否真实存在（AST 核对，不导入测试模块）。"""
    path_part, *names = test_id.split("::")
    path = REPO_ROOT / path_part
    if not path.is_file():
        return False
    tree = ast.parse(path.read_text(encoding="utf-8"))
    node: ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef = tree
    for raw_name in names:
        name = raw_name.split("[", 1)[0]
        found: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef | None = None
        for child in ast.iter_child_nodes(node):
            if (
                isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                and child.name == name
            ):
                found = child
                break
        if found is None:
            return False
        node = found
    return True


CELLS = _parse_cells()


class TestMatrixDoc:
    def test_section_exists(self) -> None:
        assert SECTION_HEADING in TESTING_DOC.read_text(encoding="utf-8")

    def test_all_four_matrices_are_present(self) -> None:
        present = {cell.matrix for cell in CELLS}
        for expected in EXPECTED_MATRICES:
            assert any(name.startswith(expected) for name in present), (
                f"缺了 {expected}（现有：{sorted(present)}）"
            )

    def test_every_matrix_has_enough_cells(self) -> None:
        for expected in EXPECTED_MATRICES:
            count = len([cell for cell in CELLS if cell.matrix.startswith(expected)])
            assert count >= MIN_CELLS_PER_MATRIX, f"{expected} 只有 {count} 格"

    def test_every_cell_states_scenario_and_expectation(self) -> None:
        for cell in CELLS:
            assert cell.scenario, f"{cell.matrix} {cell.cell_id} 没写场景"
            assert cell.expectation, f"{cell.matrix} {cell.cell_id} 没写期望"

    def test_cell_ids_are_unique(self) -> None:
        ids = [cell.cell_id for cell in CELLS]
        assert len(ids) == len(set(ids)), f"格子编号重复：{sorted(ids)}"

    def test_each_cell_has_its_own_case_within_a_matrix(self) -> None:
        """同一张矩阵内不得两格共用同一个用例（**按归一化后的 id 比**）。

        参数化别名（``test_x[a]`` / ``test_x[b]``）算同一个函数——不归一化就会漏判。
        """
        for expected in EXPECTED_MATRICES:
            used = [_normalize(cell.test_id) for cell in CELLS if cell.matrix.startswith(expected)]
            duplicates = sorted({item for item in used if used.count(item) > 1})
            assert not duplicates, f"{expected} 里多格共用同一个用例：{duplicates}"

    def test_every_case_points_at_a_test_function(self) -> None:
        """用例 id 的最后一段必须是 ``test_`` 开头的函数（不能指向类或模块）。"""
        offenders = [
            cell.test_id
            for cell in CELLS
            if not _normalize(cell.test_id).split("::")[-1].startswith("test_")
        ]
        assert not offenders, f"矩阵里有格子没指到用例函数：{offenders}"

    def test_every_referenced_case_exists(self) -> None:
        missing = sorted({cell.test_id for cell in CELLS if not _test_exists(cell.test_id)})
        assert not missing, f"矩阵引用了不存在的用例：{missing}"

    def test_matrix_covers_the_four_areas(self) -> None:
        """四张矩阵各自至少覆盖一条"跨智能体"的格子——否则退化成单智能体矩阵。"""
        for expected in EXPECTED_MATRICES:
            cells = [cell for cell in CELLS if cell.matrix.startswith(expected)]
            assert any(
                any(word in cell.scenario for word in ("父", "子", "跨智能体", "队列"))
                for cell in cells
            ), f"{expected} 没有任何跨智能体 / 队列格子"
