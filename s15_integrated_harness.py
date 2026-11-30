"""Chapter 15: combine team tasks and MCP in one foreground agent session."""

from functools import partial

import s13_agent_teams as s13
from team_runtime import TeamRuntime


def main(*, chapter="s15 Integrated Harness", workflow_enabled=False, goal_enabled=False):
    s13.main(chapter=chapter, team_type=partial(TeamRuntime, auto_report=True),
             mcp_enabled=True, workflow_enabled=workflow_enabled, goal_enabled=goal_enabled)


if __name__ == "__main__":
    main()
