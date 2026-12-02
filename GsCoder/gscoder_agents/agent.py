"""注册 GsCoder 能力代理节点（coder_agent、code_reviewer_agent）。"""

from __future__ import annotations

from gsuid_core.ai_core.agent_node import (
    INTERNAL_DATA_PACK,
    AgentNode,
    get_node,
    register_agent_node,
)

from .prompts import CODER_AGENT_PROMPT, CODE_REVIEWER_PROMPT
from ..gscoder_tools import CODER_AGENT_TOOLS, CODE_REVIEWER_TOOLS
from ..gscoder_config.config import is_master_only_scope, register_config_listener

_CODER_SHARED_PLUMBING: tuple[str, ...] = (
    "artifact_put",
    "artifact_get",
    "artifact_list",
    "read_handle",
    "_get_current_date",
)

_CODER_BASE_WHEN = (
    "需要多文件软件工程开发、零拷贝编写并安装热加载插件、挂载本地 Git 仓库修改源码、"
    "回溯修复历史编码任务引入的代码缺陷、运行 pytest/ruff 自测闭环，"
    "或通过已授权白名单向 GitHub 推送分支与创建 PR。"
)
_REVIEWER_BASE_WHEN = (
    "需要对本地代码仓库、分支差异、远端 GitHub Pull Request 或历史 GsCoder 开发任务的会话与 Diff 记录"
    "做严格只读代码审查与缺陷根因复盘，或向白名单仓库提交经主人确认的 PR Review 意见。"
)


def _when_for_scope(base_when: str, master_only: bool) -> str:
    suffix = "仅主人可委派。" if master_only else "非主人调用时自动隔离在个人任务工作区内。"
    return f"{base_when}{suffix}"


def sync_coder_nodes_access_scope() -> None:
    """将 WebConsole 或私聊修改的 access_scope 实时同步到内存中的 AgentNode 注册表。"""
    master_only = is_master_only_scope()
    coder_node = get_node("coder_agent")
    if coder_node is not None and coder_node.plugin == "GsCoder":
        coder_node.master_only = master_only
        coder_node.when_to_use = _when_for_scope(_CODER_BASE_WHEN, master_only)
    reviewer_node = get_node("code_reviewer_agent")
    if reviewer_node is not None and reviewer_node.plugin == "GsCoder":
        reviewer_node.master_only = master_only
        reviewer_node.when_to_use = _when_for_scope(_REVIEWER_BASE_WHEN, master_only)


register_config_listener(sync_coder_nodes_access_scope)


def register_coder_agents() -> None:
    master_only = is_master_only_scope()
    register_agent_node(
        AgentNode(
            node_id="coder_agent",
            display_name="软件工程代理",
            prompt=CODER_AGENT_PROMPT,
            prompt_style="plain",
            when_to_use=_when_for_scope(_CODER_BASE_WHEN, master_only),
            match_keywords=[
                "coder_agent",
                "gscoder",
                "软件工程",
                "代码工程",
                "工程开发",
                "仓库开发",
                "修改源码",
                "worktree",
                "修复代码bug",
            ],
            tool_packs=[],
            tool_names=[*CODER_AGENT_TOOLS, *_CODER_SHARED_PLUMBING],
            shared_tool_names=["coder_search_history"],
            workspace_writable=True,
            allow_task_backfill=False,
            master_only=master_only,
            source="plugin",
            plugin="GsCoder",
        )
    )
    register_agent_node(
        AgentNode(
            node_id="code_reviewer_agent",
            display_name="代码审查代理",
            prompt=CODE_REVIEWER_PROMPT,
            prompt_style="plain",
            when_to_use=_when_for_scope(_REVIEWER_BASE_WHEN, master_only),
            match_keywords=[
                "code_reviewer_agent",
                "代码审查",
                "codereview",
                "code review",
                "pr review",
                "审查pr",
                "审查代码",
                "走查代码",
                "代码复盘",
            ],
            tool_packs=[INTERNAL_DATA_PACK],
            tool_names=[*CODE_REVIEWER_TOOLS, "_get_current_date"],
            shared_tool_names=["coder_search_history"],
            workspace_writable=False,
            allow_task_backfill=False,
            master_only=master_only,
            source="plugin",
            plugin="GsCoder",
        )
    )
