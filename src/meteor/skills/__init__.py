"""技能（M6-8）：按需加载的说明书数据。

装载与格式校验在 ``meteor.skills.loading``；工具在 ``meteor.tools.skill``；
接线（索引段、只读根、工具注册）在 ``meteor.app.skills_wiring``。
"""

from meteor.skills.loading import (
    SKILLS_DIR_MODE,
    SKILLS_DIR_NAME,
    VERIFICATION_HEADING,
    Skill,
    SkillError,
    check_skills_dir,
    load_skill_file,
    load_skills,
    parse_skill_name,
    render_skill_index,
)

__all__ = [
    "SKILLS_DIR_MODE",
    "SKILLS_DIR_NAME",
    "VERIFICATION_HEADING",
    "Skill",
    "SkillError",
    "check_skills_dir",
    "load_skill_file",
    "load_skills",
    "parse_skill_name",
    "render_skill_index",
]
