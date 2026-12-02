"""GsCoder 工作区初始化与 Git 只读审阅工具（支持 plugin 零拷贝模式、scratch 与 worktree）。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from pydantic_ai import RunContext

from gsuid_core.models import Event
from gsuid_core.ai_core.models import ToolContext
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.ai_core.tool_risk import event_is_master

from .common import visible_to_coder_nodes, ensure_session_workspace
from ..utils.ledger import WorkspaceSessionState, get_or_create_ledger, save_ledger_checkpoint_sync
from ..utils.worktree import inspect_git_repo, create_git_worktree, remove_git_worktree
from ..utils.permissions import (
    AccessDecision,
    gate_or_run_once,
    get_ceiling_root,
    resolve_coder_path,
    check_coder_operator,
    evaluate_read_access,
    format_rel_to_ceiling,
    record_coder_violation,
)
from ..utils.repo_context import build_repo_context_report, _discover_workspace_skills_sync
from ..utils.repo_registry import build_toolchain_env, get_registered_repo, list_registered_repos
from ..gscoder_config.config import get_bool_cfg, get_permission_mode
from ..utils.history_archive import render_board_view, sync_ledger_checkpoint

_PLUGIN_QUICKREF = """### GsCore 插件最小标准嵌套结构（直接按此落盘，无需翻阅核心源码）
```text
<PluginName>/
  __nest__.py             # 空文件：声明嵌套加载（不要建外层 __init__.py 以免遮蔽包名）
  pyproject.toml          # [project] name / version / dependencies = []
  <PluginName>/
    __init__.py           # Plugins(name='<PluginName>', force_prefix=['<前缀>'], allow_empty_prefix=False)
    __full__.py           # 空文件
    main/__init__.py      # sv = SV('...'); @sv.on_command('命令') async def fn(bot, ev)
tests/test_<name>.py      # 离线 pytest 单测
```
- **命令前缀规范**：优先设置显式 `force_prefix=['<前缀>']` 且 `allow_empty_prefix=False`，
  避免裸命令污染群聊；参数为 `ev.text.strip()`，回复用 `await bot.send('文本')`。
- **安装契约**：`coder_install_plugin(plugin_name='<PluginName>')` 将 `<PluginName>/` 复制至
  `gsuid_core/plugins/<PluginName>/`（校验含 `.py` 且通过自测），经主人审批后热加载，热加载失败自动回滚。"""


async def _finish_workspace_init(
    state: WorkspaceSessionState,
    ev: Event | None,
    log_message: str,
) -> tuple[str, str]:
    rec_row = await sync_ledger_checkpoint(
        state, ev=ev, status="running", log_event="step_started", log_message=log_message
    )
    await asyncio.to_thread(save_ledger_checkpoint_sync, state)
    op_filter = None if event_is_master(ev) else (str(ev.user_id).strip() if ev is not None else "")
    board_banner = await render_board_view(
        current_task_id=state.kanban_task_id or state.key,
        current_target=state.target_name,
        current_dirty=state.dirty_files,
        view="overview",
        limit=5,
        compact_for_init=True,
        operator_filter=op_filter,
    )
    return rec_row.record_uid, board_banner


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_coder_operator,
    visible_when=visible_to_coder_nodes,
    hide_from_main=True,
    code_callable=False,
)
async def coder_init_workspace(
    ctx: RunContext[ToolContext],
    mode: str = "scratch",
    repo_alias: str = "",
    base_ref: str = "",
) -> str:
    """初始化当前编码任务的工作区并加载上下文规范（AGENTS.md / 目录结构 / 技能索引 / 编码看板态势）。

    Args:
        ctx: 工具执行上下文
        mode: 工作区模式，可选 "plugin" / "scratch" / "worktree"
        repo_alias: mode="worktree" 时必填的已授权仓库别名
        base_ref: mode="worktree" 时可选的基线分支或提交引用
    """
    ev = ctx.deps.ev
    caller_is_master = event_is_master(ev)
    state = get_or_create_ledger(ev=ev)
    norm_mode = mode.strip().lower() or "scratch"
    if not caller_is_master and norm_mode != "scratch":
        return (
            "⛔ 权限隔离：非主人会话仅支持独立的 `scratch` 工作区模式"
            "（不支持宿主机 `plugin` 热加载与本地 `worktree` 仓库挂载）。"
        )
    discover_skills = get_bool_cfg("auto_discover_repo_skills", True)
    ceiling = get_ceiling_root()
    perm_mode = get_permission_mode()

    if norm_mode in ("plugin", "scratch"):
        state.mode = norm_mode
        state.subdir = ""
        state.repo_alias = ""
        state.origin_repo = None
        state.worktree_dir = None
        state.worktree_branch = ""
        state.base_ref = ""
        state.initialized = True
        _, ws_root = await ensure_session_workspace(state)
        py_roots = [ws_root, ceiling] if caller_is_master else [ws_root]
        state.extra_env = build_toolchain_env(pythonpath_root=py_roots)

        if norm_mode == "plugin":
            host_skills = await asyncio.to_thread(_discover_workspace_skills_sync, ceiling) if discover_skills else ""
            state.verify_cmd = "pytest -q"
            rec_uid, board_banner = await _finish_workspace_init(state, ev, "初始化零拷贝 plugin 工作区")
            parts = [
                f"✅ 已初始化 `plugin` 零拷贝插件开发工作区（模式：`{perm_mode}` | 归档号：`{rec_uid}`）。",
                f"- 可写工作目录：`{ws_root}`（在 `<PluginName>/` 写插件，在 `tests/` 写离线单测）",
                f"- 只读宿主根层级：`{ceiling}`（按需读 `@host/.agents/skills/gscore-plugin-development/SKILL.md`）",
                _PLUGIN_QUICKREF,
                board_banner,
            ]
            if host_skills:
                parts.append(host_skills)
            return "\n\n".join(parts)

        report, v_cmd = await build_repo_context_report(ws_root, include_repo_skills=discover_skills)
        state.verify_cmd = v_cmd
        rec_uid, board_banner = await _finish_workspace_init(state, ev, "初始化 scratch 独立工作区")
        repos = await asyncio.to_thread(list_registered_repos) if caller_is_master else {}
        repo_hint = f"\n可挂载的授权 Git 仓库别名：{', '.join(sorted(repos.keys()))}" if repos else ""
        mode_tag = perm_mode if caller_is_master else "isolated_scratch"
        return (
            f"✅ 已初始化 `scratch` 独立工作区（模式：`{mode_tag}` | 归档号：`{rec_uid}`）。\n\n"
            f"{board_banner}\n\n{report}{repo_hint}"
        )

    if norm_mode == "worktree":
        repos = await asyncio.to_thread(list_registered_repos)
        if not repo_alias.strip():
            avail = ", ".join(sorted(repos.keys())) if repos else "（暂无已登记仓库）"
            return f"错误：worktree 模式必须指定 `repo_alias`。当前可用别名：{avail}"
        rec = await asyncio.to_thread(get_registered_repo, repo_alias.strip())
        if rec is None:
            avail = ", ".join(sorted(repos.keys())) if repos else "（暂无）"
            return f"错误：未找到已授权仓库别名 `{repo_alias}`。当前可用别名：{avail}"

        if state.mode == "worktree" and state.origin_repo is not None and state.worktree_dir is not None:
            await remove_git_worktree(state.origin_repo, state.worktree_dir, state.worktree_branch)
            state.worktree_dir = None
            state.worktree_branch = ""
            state.origin_repo = None

        art_root, _ = await ensure_session_workspace(state)
        wt_dir = art_root / "repo"
        branch_name = f"gscoder/{state.key[-10:].replace('_', '-')}"
        eff_ref = base_ref.strip() or rec["default_branch"] or "HEAD"
        origin_path = Path(rec["path"])
        ok, wt_msg = await create_git_worktree(origin_path, wt_dir, branch_name, base_ref=eff_ref)
        if not ok:
            return f"错误：{wt_msg}"

        state.mode = "worktree"
        state.subdir = "repo"
        state.repo_alias = rec["alias"]
        state.target_name = rec["alias"]
        state.origin_repo = origin_path
        state.worktree_dir = wt_dir
        state.worktree_branch = branch_name
        state.base_ref = eff_ref
        state.extra_env = build_toolchain_env(rec["python_bin"], pythonpath_root=[wt_dir, ceiling])
        state.initialized = True

        _, ws_root = await ensure_session_workspace(state)
        report, v_cmd = await build_repo_context_report(
            ws_root, include_repo_skills=discover_skills, configured_verify_cmd=rec["verify_cmd"]
        )
        state.verify_cmd = v_cmd
        rec_uid, board_banner = await _finish_workspace_init(
            state, ctx.deps.ev, f"挂载 Git Worktree 仓库 `{rec['alias']}` 分支 `{branch_name}`"
        )
        return f"✅ {wt_msg}（模式：`{perm_mode}` | 归档号：`{rec_uid}`）\n\n{board_banner}\n\n{report}"

    return f"错误：未知的工作区模式 `{mode}`，支持 `plugin`、`scratch` 或 `worktree`。"


@ai_tools(
    category="default",
    capability_domain="代码工程",
    check_func=check_coder_operator,
    visible_when=visible_to_coder_nodes,
    hide_from_main=True,
    code_callable=True,
)
async def coder_git_inspect(
    ctx: RunContext[ToolContext],
    action: str = "status",
    ref: str = "",
    path: str = "",
    repo_dir: str = ".",
) -> str:
    """只读查看当前工作区或 `@host/<仓库目录>` 的 Git 状态、差异或提交记录。

    Args:
        ctx: 工具执行上下文
        action: 审阅动作，可选 "status" / "diff" / "log" / "show"
        ref: 可选分支名或提交号（如 "HEAD~1"）
        path: 可选相对路径过滤
        repo_dir: 目标 Git 仓库目录，默认 "."（可传 `@host` 或 `@host/gsuid_core/plugins/<Name>`）
    """
    ev = ctx.deps.ev
    caller_is_master = event_is_master(ev)
    state = get_or_create_ledger(ev=ev)
    _, ws_root = await ensure_session_workspace(state)
    ceiling = get_ceiling_root()
    target_repo = resolve_coder_path(repo_dir, ws_root, for_write=False, ceiling=ceiling, is_master=caller_is_master)
    verdict = evaluate_read_access(target_repo, ws_root, raw_path=repo_dir, ceiling=ceiling, is_master=caller_is_master)
    if verdict.decision == AccessDecision.DENY:
        await record_coder_violation(verdict.reason)
        return verdict.reason

    async def _do_inspect() -> str:
        return await inspect_git_repo(target_repo, action=action, ref=ref, path_filter=path)

    if verdict.decision == AccessDecision.ASK_ONCE:
        rel_disp = format_rel_to_ceiling(target_repo, ceiling)
        return await gate_or_run_once(
            ctx.deps.ev,
            tool_name="coder_git_inspect",
            target_desc=f"git_inspect:{target_repo}:{action}:{ref}:{path}",
            title=f"申请单次查看受限目录 Git 状态 {rel_disp}",
            effect=f"执行只读 git {action}（目录 `{rel_disp}`）",
            run_once=_do_inspect,
        )
    return await _do_inspect()
