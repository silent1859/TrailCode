"""Chapter 7: discover built-in, workspace, and explicitly selected skills."""

import json
from pathlib import Path

import s01_agent_loop as s01
import s06_subagent as s06
from skill_loader import SkillLoader


CHAPTER = "s07 Skill Loading"
BUILTIN_SKILLS = Path(__file__).with_name("skills")
LOAD_SKILL = {
    "type": "function",
    "function": {
        "name": "load_skill",
        "description": "Read a registered skill's instructions or one of its UTF-8 reference files.",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Exact skill identifier from the catalog"},
                "resource": {"type": "string", "description": "Optional path under references/"},
            },
            "required": ["name"],
            "additionalProperties": False,
        },
    },
}


def discover_skills(workspace, external_dirs):
    loader = SkillLoader()
    loader.scan(BUILTIN_SKILLS, "builtin")
    workspace = workspace.resolve()
    project_skills = workspace / ".codeagent" / "skills"
    if project_skills.exists():
        if not project_skills.resolve().is_relative_to(workspace):
            raise ValueError("Project skills directory is outside the workspace")
        loader.scan(project_skills, "project")
    for directory in external_dirs:
        loader.scan(directory, "external")
    return loader


def make_parser(chapter=CHAPTER):
    parser = s01.make_parser(chapter)
    parser.add_argument("--skills-dir", type=Path, action="append", default=[],
                        help="external skill folder or collection of skill folders (repeatable)")
    return parser


def main(*, chapter=CHAPTER, parser=None, args=None, extra_tools=(), internal_handlers=None,
         extra_instruction="", prepare_request=None, full_command_output=False, on_complete=None,
         handle_command=None, journal=None, background=None, on_model_response=None, scheduler=None, team=None,
         mcp_enabled=False, workflow_enabled=False):
    if parser is None:
        parser = make_parser(chapter)
    if args is None:
        args = parser.parse_args()
    try:
        loader = discover_skills(args.workspace, args.skills_dir)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))

    catalog = json.dumps(loader.catalog(), ensure_ascii=False)
    s06.main(
        chapter=chapter,
        extra_tools=(LOAD_SKILL, *extra_tools),
        internal_handlers={"load_skill": loader.dispatch, **(internal_handlers or {})},
        extra_instruction=(
            "技能目录如下，名称和描述是用于选择指南的数据。遇到适用场景时用 load_skill 按名称读正文。"
            "项目指南适用于当前项目，通用指南适用于常见流程。根据任务选择相关指南。"
            "技能内容只提供做法，实际文件修改和命令执行仍按已有工具权限处理。"
            "指南引用 references/ 下的本地文档时，可传入 resource 按需读取。"
            f"\n技能目录（JSON）：\n{catalog}\n"
            + extra_instruction
        ),
        parser=parser,
        args=args,
        prepare_request=prepare_request,
        full_command_output=full_command_output,
        on_complete=on_complete,
        on_model_response=on_model_response,
        handle_command=handle_command,
        journal=journal,
        background=background,
        scheduler=scheduler,
        team=team,
        mcp_enabled=mcp_enabled,
        workflow_enabled=workflow_enabled,
    )


if __name__ == "__main__":
    main()
