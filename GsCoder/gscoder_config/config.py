"""GsCoder 插件配置模块。"""

from __future__ import annotations

import fnmatch
from typing import Literal, Callable

from gsuid_core.utils.plugins_config.models import (
    GSC,
    GsIntConfig,
    GsStrConfig,
    GsBoolConfig,
    GsListStrConfig,
)
from gsuid_core.utils.plugins_config.gs_config import StringConfig

from ..utils.resource import CONFIG_FILE

PermissionMode = Literal["request_review", "turbo"]
AccessScope = Literal["master_only", "all_users"]

_CONFIG_LISTENERS: list[Callable[[], None]] = []


def register_config_listener(listener: Callable[[], None]) -> None:
    if listener not in _CONFIG_LISTENERS:
        _CONFIG_LISTENERS.append(listener)


class _GsCoderStringConfig(StringConfig):
    """配置写回磁盘后同步触发内存态能力节点更新，实现 WebConsole 保存即时生效。"""

    def write_config(self) -> None:
        super().write_config()
        for listener in list(_CONFIG_LISTENERS):
            listener()


CONFIG_DEFAULT: dict[str, GSC] = {
    "access_scope": GsStrConfig(
        title="允许调用的用户范围",
        desc=(
            "master_only（默认，仅 Bot 主人可委派编码与审查代理）"
            "或 all_users（允许非主人调用；非主人强制隔离在其自身任务的独立 scratch 工作区与公开 PR 只读审查内，"
            "禁止访问他人工作区与宿主机目录、禁止本地 Worktree/装插件/推 GitHub、历史按本人隔离；保存即生效）。"
        ),
        data="master_only",
        options=["master_only", "all_users"],
    ),
    "permission_mode": GsStrConfig(
        title="本地权限模式",
        desc=(
            "request_review（仅隔离静态校验与当前工作区免审，pytest/自由终端与跨区读写均需单次审批）"
            "或 turbo（gsuid_core 根层级内非敏感文件与非灾难命令免审批；安装、合并与 GitHub 写仍强制审批）。"
        ),
        data="request_review",
        options=["request_review", "turbo"],
    ),
    "github_pat": GsStrConfig(
        title="GitHub Fine-Grained PAT",
        desc="仅用于 GsCoder 访问私有仓或写操作，强烈建议使用限定单仓权限的 Fine-Grained PAT；留空仅可匿名读公开 PR。",
        data="",
        secret=True,
    ),
    "github_write_enabled": GsBoolConfig(
        title="允许 GitHub 远端写操作",
        desc="开启后才允许对 allowed_github_repos 白名单内的仓库发起 PR Review 或分支推送（每次仍需主人单次审批）。",
        data=False,
    ),
    "allowed_github_repos": GsListStrConfig(
        title="GitHub 写操作白名单仓库",
        desc="允许推送分支或提交 PR Review 的仓库列表（如 owner/repo 或 owner/*），留空禁止全部远端写操作。",
        data=[],
    ),
    "auto_cleanup_worktree": GsBoolConfig(
        title="完成后自动清理临时 Worktree",
        desc="打包、推送或合并完成后自动卸载临时 Git Worktree 释放磁盘占用。",
        data=True,
    ),
    "default_timeout": GsIntConfig(
        title="默认命令超时（秒）",
        desc="单次 coder_shell 前台命令默认等待秒数（上限 600 秒）。",
        data=120,
        max_value=600,
    ),
    "max_output_chars": GsIntConfig(
        title="终端输出保留字符数",
        desc="单次命令标准输出/错误保尾截断上限，完整日志落盘 data/GsCoder/logs/。",
        data=3600,
        max_value=100000,
    ),
    "max_read_chars": GsIntConfig(
        title="单次读文件字符上限",
        desc="coder_read_file / coder_grep / coder_list_files 单次返回的最大字符数。",
        data=3600,
        max_value=120000,
    ),
    "auto_discover_repo_skills": GsBoolConfig(
        title="自动索引工作区仓库技能",
        desc="当工作区含 .agents/skills/*/SKILL.md 时，自动生成技能摘要目录供按需读取。",
        data=True,
    ),
    "require_verification": GsBoolConfig(
        title="启用改后必验门",
        desc="修改代码后未通过退出码为 0 的真实校验命令前，阻断打包、安装、合并与推送。",
        data=True,
    ),
}

GSCODER_CONFIG = _GsCoderStringConfig("GsCoder", CONFIG_FILE, CONFIG_DEFAULT)


def get_int_cfg(key: str, fallback: int, *, min_value: int = 1) -> int:
    val = GSCODER_CONFIG.get_config(key).data
    if isinstance(val, int) and not isinstance(val, bool):
        return max(min_value, val)
    return max(min_value, fallback)


def get_bool_cfg(key: str, fallback: bool) -> bool:
    val = GSCODER_CONFIG.get_config(key).data
    return bool(val) if isinstance(val, bool) else fallback


def get_str_cfg(key: str, fallback: str = "") -> str:
    val = GSCODER_CONFIG.get_config(key).data
    return val.strip() if isinstance(val, str) else fallback


def get_str_list_cfg(key: str) -> list[str]:
    val = GSCODER_CONFIG.get_config(key).data
    if not isinstance(val, list):
        return []
    return [str(x).strip() for x in val if isinstance(x, str) and str(x).strip()]


def is_github_repo_write_allowed(repo_full_name: str) -> tuple[bool, str]:
    """检查 GitHub 远端写开关与仓库白名单策略。"""
    if not get_bool_cfg("github_write_enabled", False):
        return (
            False,
            "⛔ 安全拦截：配置项 `github_write_enabled` 为关闭状态。"
            "请先开启 `github_write_enabled`、填写 `github_pat` 并配置 `allowed_github_repos` 白名单。",
        )
    patterns = get_str_list_cfg("allowed_github_repos")
    if not patterns:
        return False, "⛔ 安全拦截：`allowed_github_repos` 仓库白名单为空，已拒绝全部 GitHub 写操作。"
    target = repo_full_name.strip().lower()
    for pat in patterns:
        p_low = pat.strip().lower()
        if p_low and (p_low == target or fnmatch.fnmatch(target, p_low)):
            return True, ""
    return False, f"⛔ 安全拦截：目标仓库 `{repo_full_name}` 不在 `allowed_github_repos` 白名单 `{patterns}` 内。"


def get_permission_mode() -> PermissionMode:
    val = get_str_cfg("permission_mode", "request_review").lower()
    return "turbo" if val == "turbo" else "request_review"


def set_permission_mode(mode: PermissionMode) -> bool:
    return GSCODER_CONFIG.set_config("permission_mode", mode)


def get_access_scope() -> AccessScope:
    val = get_str_cfg("access_scope", "master_only").lower()
    return "all_users" if val == "all_users" else "master_only"


def is_master_only_scope() -> bool:
    return get_access_scope() != "all_users"


def set_access_scope(scope: AccessScope) -> bool:
    return GSCODER_CONFIG.set_config("access_scope", scope)
