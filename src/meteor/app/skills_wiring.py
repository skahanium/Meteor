"""技能接线（M6-8）：装载技能、把索引段挂进规格、注册 ``load_skill`` 工具。

**装载期失败 = 报错退出**（与运行期"工具返回可读错误"是两回事）：
格式不对、缺"怎么验证做对了"一节、目录落在工作区内、目录权限过宽——一律大声报出来，
不跳过、不静默接受。一份没装上的技能如果被"容错"掉，索引就少了一条，模型永远不会去加载它。

**技能不可写**在这里落成判定器上的**只读根**：技能目录算边界内（读零打扰），
但写与"申请授权去写"一律 deny（所有档位下都拦）。
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from meteor.agent.handle import AgentHandle
from meteor.config import Config
from meteor.permission.paths import normalize
from meteor.session import default_state_dir
from meteor.skills import SKILLS_DIR_NAME, Skill, load_skills, render_skill_index
from meteor.tools.skill import make_load_skill_tool
from meteor.types import SystemSection

__all__ = ["resolve_skills_dir", "wire_skills"]

#: 索引段在 ``AgentSpec.system_sections`` 里的名字（重复接线时替换而不是叠加）。
_INDEX_SECTION = "skills"


def resolve_skills_dir(config: Config, *, state_dir: Path | None = None) -> Path:
    """技能目录：配置 ``[skills] dir`` 优先，否则 ``<state_dir>/skills``。

    只解析路径，**不校验**——"必须在工作区之外"由装载处与每次 ``load_skill`` 校验。
    """
    if config.skills_dir is not None:
        return normalize(config.skills_dir)
    base = state_dir if state_dir is not None else default_state_dir()
    return normalize(base / SKILLS_DIR_NAME)


def wire_skills(agent: AgentHandle, *, skills_dir: Path) -> tuple[Skill, ...]:
    """装载技能并装到句柄上；返回装好的技能（没有技能时返回空元组，什么都不改）。

    索引段追加在 ``spec.system_sections`` **末尾**：前面几段（identity / environment）
    不动，增删技能只让缓存失效一次。全文**不**进系统提示——按需用 ``load_skill`` 读。

    Raises:
        SkillError: 目录不合规（工作区内 / 权限过宽）或某份技能格式不对。
    """
    skills = load_skills(skills_dir, workspace=agent.spec.boundary.workspace)
    if not skills:
        return ()

    sections = tuple(
        section for section in agent.spec.system_sections if section.name != _INDEX_SECTION
    )
    agent.spec = replace(
        agent.spec,
        system_sections=sections
        + (SystemSection(name=_INDEX_SECTION, content=render_skill_index(skills)),),
    )
    if "load_skill" not in agent.tools:
        # 追加在最后：工具说明书顺序稳定，前缀缓存不因新增工具整体失效。
        agent.tools.register(make_load_skill_tool(skills_dir))
    # 已注册过就不再注册——**重复接线假定目录没变**（当前所有调用路径每个句柄只接一次；
    # REPL 的 /fork 走的是"沿用父分支的注册表与规格"，不重装）。
    return skills
