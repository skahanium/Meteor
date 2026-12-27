"""权限层：进程内判定、规则集与路径规范化（M3 / ADR-0006 / ADR-0018）。

依赖方向（解耦地图 #4）：``tools/pipeline.py`` → ``permission/`` → ``types.py``。
本包**不导入** ``tools`` / ``agent`` / ``app`` / ``model`` / ``context``——
判定是纯函数，谁都能单独测它。

**"安全在管道里，不在工具里"**：工具只声明事实（哪个参数是路径、是读还是写），
判断全部在这里与管道里做。
"""

from meteor.permission.boundary import (
    MODE_RANK,
    BoundaryWidenError,
    narrow_boundary,
    narrowed_boundary_ok,
)
from meteor.permission.engine import (
    CONSTITUTIONAL_TARGETS,
    AccessRequest,
    Decision,
    PermissionEngine,
)
from meteor.permission.paths import display_path, is_within, is_within_any, normalize
from meteor.permission.rules import (
    DEFAULT_PERMISSIONS_PATH,
    Rule,
    RuleError,
    RuleSet,
    load_rules,
)

__all__ = [
    "AccessRequest",
    "Decision",
    "PermissionEngine",
    "CONSTITUTIONAL_TARGETS",
    "BoundaryWidenError",
    "MODE_RANK",
    "narrow_boundary",
    "narrowed_boundary_ok",
    "Rule",
    "RuleSet",
    "RuleError",
    "load_rules",
    "DEFAULT_PERMISSIONS_PATH",
    "normalize",
    "is_within",
    "is_within_any",
    "display_path",
]
