"""GsCoder 工具模块汇总导入入口。"""

from __future__ import annotations

from . import (
    file_tools as file_tools,
    shell_tools as shell_tools,
    github_tools as github_tools,
    search_tools as search_tools,
    deliver_tools as deliver_tools,
    history_tools as history_tools,
    workspace_tools as workspace_tools,
)

CODER_AGENT_TOOLS: tuple[str, ...] = (
    "coder_init_workspace",
    "coder_inspect_board",
    "coder_search_history",
    "coder_inspect_run",
    "coder_read_file",
    "coder_write_file",
    "coder_edit_file",
    "coder_list_files",
    "coder_grep",
    "coder_shell",
    "coder_git_inspect",
    "coder_finalize",
    "coder_install_plugin",
    "coder_merge_worktree",
    "coder_github_status",
    "coder_github_fetch_pr",
    "coder_github_review_pr",
    "coder_github_push",
)

CODE_REVIEWER_TOOLS: tuple[str, ...] = (
    "coder_init_workspace",
    "coder_inspect_board",
    "coder_search_history",
    "coder_inspect_run",
    "coder_read_file",
    "coder_list_files",
    "coder_grep",
    "coder_git_inspect",
    "coder_github_status",
    "coder_github_fetch_pr",
    "coder_github_review_pr",
)
