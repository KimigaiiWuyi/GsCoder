"""GsCoder 主人私聊管理命令（仅限私聊 DIRECT + 双重主人校验，防止群聊暴露宿主路径与配置）。"""

from __future__ import annotations

import asyncio
from pathlib import Path

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.models import Event
from gsuid_core.ai_core.tool_risk import event_is_master

from ..utils.ledger import terminate_all_bg_jobs
from ..database.models import GsCoderRunRecord, ensure_run_record_table
from ..utils.permissions import get_ceiling_root, format_rel_to_ceiling
from ..utils.repo_registry import bind_repo, unbind_repo, list_registered_repos
from ..gscoder_config.config import (
    get_str_cfg,
    get_bool_cfg,
    get_access_scope,
    get_str_list_cfg,
    set_access_scope,
    get_permission_mode,
    set_permission_mode,
)
from ..utils.history_archive import render_board_view, render_run_inspection, parse_dirty_files_json

sv_coder_admin = SV("GsCoder仓库管理", pm=0, area="DIRECT")


@sv_coder_admin.on_command(("模式", "权限", "mode", "perm"), block=True)
async def cmd_permission_mode(bot: Bot, ev: Event) -> None:
    if not event_is_master(ev):
        return
    arg = ev.text.strip().lower()
    if not arg:
        cur = get_permission_mode()
        scope = get_access_scope()
        pat = get_str_cfg("github_pat").strip()
        gh_line = (
            f"已配置专属 `github_pat`（已脱敏，长度 {len(pat)}）"
            if pat
            else "未配置（公开 PR 可免令牌读取；写操作需在 WebConsole 配置 `github_pat`）"
        )
        gh_w = get_bool_cfg("github_write_enabled", False)
        gh_repos = get_str_list_cfg("allowed_github_repos")
        scope_desc = (
            "仅主人可触发"
            if scope == "master_only"
            else "所有人可触发（非主人强制隔离在其自身任务的独立工作区与公开 PR 只读审查内）"
        )
        mode_desc = (
            "Request Review（仅工作区写与隔离静态检查免审，pytest/自由终端与跨区读写均需单次审批）"
            if cur == "request_review"
            else "Turbo（gsuid_core 根层级内非敏感读写免审；插件安装热加载、原仓合并与 GitHub 写操作仍强制审批）"
        )
        await bot.send(
            f"🛡️ GsCoder 当前权限状态（仅私聊可见）：\n"
            f"- 允许调用范围：`{scope}` — {scope_desc}\n"
            f"- 本地权限模式：`{cur}` — {mode_desc}\n"
            f"- GitHub PAT：{gh_line}\n"
            f"- GitHub 远端写开关：`{gh_w}` | 白名单仓库：`{gh_repos or ['（空）']}`\n"
            "切换指令：`coder模式 review` / `coder模式 turbo` | `coder模式 master` / `coder模式 all`"
        )
        return

    if arg in ("master", "master_only", "仅主人"):
        ok = await asyncio.to_thread(set_access_scope, "master_only")
        await bot.send(
            "🔒 已将调用范围切换为 `master_only`（仅 Bot 主人可委派编码与审查代理）。" if ok else "❌ 写入配置失败。"
        )
        return

    if arg in ("all", "all_users", "所有人"):
        ok = await asyncio.to_thread(set_access_scope, "all_users")
        await bot.send(
            "👥 已将调用范围切换为 `all_users`（非主人仅限在各自独立任务工作区内运行 `scratch` 与只读审阅公开 PR）。"
            if ok
            else "❌ 写入配置失败。"
        )
        return

    if arg in ("turbo", "极速"):
        ok = await asyncio.to_thread(set_permission_mode, "turbo")
        await bot.send(
            "⚡ 已切换为 `turbo`：在 `gsuid_core` 根层级内非敏感读写免审批"
            "（核心凭据/配置/数据库永久禁止；插件安装热加载、宿主仓合并与 GitHub 写操作仍强制单次审批）。"
            if ok
            else "❌ 写入配置失败。"
        )
        return

    if arg in ("review", "request_review", "审批", "默认"):
        ok = await asyncio.to_thread(set_permission_mode, "request_review")
        await bot.send(
            "🔒 已切换为 `request_review`：\n"
            "- 免审：自身 `artifacts` 工作区写入、`gsuid_core` 非敏感只读、"
            "隔离静态检查（`python -I -m py_compile` / 原生 `ruff`）；\n"
            "- 单次审批：`pytest`/`basedpyright`/自由终端命令、非自身 `data/` 读取及工作区外写入。"
            if ok
            else "❌ 写入配置失败。"
        )
        return

    await bot.send(
        "用法：`coder模式` 查看状态，或 `coder模式 review|turbo` 切本地权限、`coder模式 master|all` 切调用范围。"
    )


@sv_coder_admin.on_command(("仓库列表", "repos"), block=True)
async def cmd_list_repos(bot: Bot, ev: Event) -> None:
    if not event_is_master(ev):
        return
    ceiling = get_ceiling_root()
    repos = await asyncio.to_thread(list_registered_repos)
    if not repos:
        await bot.send("当前未登记任何代码仓。可用 `coder绑定仓库 <别名> <仓库路径>` 添加。")
        return
    lines = ["📦 GsCoder 已授权代码仓列表（相对宿主根层级）："]
    for alias, rec in sorted(repos.items()):
        rel_p = format_rel_to_ceiling(Path(rec["path"]), ceiling)
        v_tag = f" | 验证: `{rec['verify_cmd']}`" if rec["verify_cmd"] else ""
        lines.append(f"- `{alias}` -> `{rel_p}` (branch: `{rec['default_branch']}`{v_tag})")
    await bot.send("\n".join(lines))


@sv_coder_admin.on_command(("绑定仓库", "bind"), block=True)
async def cmd_bind_repo(bot: Bot, ev: Event) -> None:
    if not event_is_master(ev):
        return
    parts = ev.text.strip().split(maxsplit=2)
    if len(parts) < 2:
        await bot.send("用法：`coder绑定仓库 <别名> <仓库路径> [默认分支]`")
        return
    ok, msg = await asyncio.to_thread(
        bind_repo, parts[0], parts[1], default_branch=parts[2].strip() if len(parts) >= 3 else "HEAD"
    )
    await bot.send(("✅ " if ok else "❌ ") + msg)


@sv_coder_admin.on_command(("解绑仓库", "unbind"), block=True)
async def cmd_unbind_repo(bot: Bot, ev: Event) -> None:
    if not event_is_master(ev):
        return
    alias = ev.text.strip()
    if not alias:
        await bot.send("用法：`coder解绑仓库 <别名>`")
        return
    ok, msg = await asyncio.to_thread(unbind_repo, alias)
    await bot.send(("✅ " if ok else "❌ ") + msg)


@sv_coder_admin.on_command(("清理后台", "killjobs"), block=True)
async def cmd_kill_bg_jobs(bot: Bot, ev: Event) -> None:
    if not event_is_master(ev):
        return
    killed = await terminate_all_bg_jobs()
    await bot.send(f"🧹 已清理 {killed} 个 GsCoder 后台任务进程树。")


@sv_coder_admin.on_command(("看板", "board"), block=True)
async def cmd_coder_board(bot: Bot, ev: Event) -> None:
    if not event_is_master(ev):
        return
    await bot.send(await render_board_view(view=ev.text.strip() or "overview", limit=12, compact_for_init=False))


@sv_coder_admin.on_command(("历史", "history"), block=True)
async def cmd_coder_history(bot: Bot, ev: Event) -> None:
    if not event_is_master(ev):
        return
    raw = ev.text.strip()
    await ensure_run_record_table()
    if raw.startswith("run_") or raw.startswith("#"):
        await bot.send(await render_run_inspection(raw, section="overview"))
        return
    rows = await GsCoderRunRecord.search_records(keyword=raw, limit=10)
    if not rows:
        await bot.send(f"未找到匹配的编码历史记录（关键词：`{raw or '全部'}`）。")
        return
    lines = ["📜 GsCoder 历史编码任务（发 `coder历史 <record_uid>` 查看详情）："]
    for r in rows:
        ord_s = f"#{r.kanban_ordinal}" if r.kanban_ordinal > 0 else r.task_id[:8]
        d_cnt = len(parse_dirty_files_json(r.dirty_files_json))
        lines.append(
            f"- `{r.record_uid}` ({ord_s}) [{r.status}] target=`{r.target_name or '-'}` "
            f"files={d_cnt} verify={r.verify_ok} | {(r.goal or r.summary)[:42]}"
        )
    await bot.send("\n".join(lines))
