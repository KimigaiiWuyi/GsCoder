# GsCoder

GsCore 软件工程级 Coding Harness 插件（要求 `gsuid_core >= 0.12.4` 及 Python `>= 3.11`）。

> [!NOTE]
> GsCoder 面向**主人（Master，遵循框架主人权限校验，高危审批由 Core 审批中心强制走主人私聊确认码）**使用。宿主机 `coder_shell` 属于进程级环境变量与路径策略隔离，**并非**操作系统内核级容器沙箱（一旦主人批准执行某条命令或切换至 `turbo`，子进程拥有与当前 Python 宿主进程相同的 OS 权限），因此默认开启 `request_review` 审批模式。

## 权限模型与安全红线

- **永久安全红线（复用 Core `workspace.is_protected_host_path` 单一真值源，所有模式生效）**：
  - 严禁越出 `gsuid_core` 根层级或访问用户主目录（子进程 `HOME` / `USERPROFILE` 隔离至空目录）；
  - 永久禁止读写核心凭据、配置、会话、备份与数据库文件（`config.json`、`*_config.json`、`*_configs.json`、`webconsole_*.json`、`mcp*.json`、`.env*`、`*.db`、`*.sqlite*`、WAL/SHM/Journal、受保护 `data/` 与 `data/ai_core/` 子目录、私钥证书及 `GsCoder` 自身目录）；
  - 拦截 NTFS 备用数据流（ADS）、`.git` 内部修改、PowerShell 编码执行与 `git push +ref` 强推；
  - 所有 Git 子进程强制注入 `-c core.hooksPath=<空目录> -c core.fsmonitor=false -c core.symlinks=false -c protocol.ext.allow=never -c core.sshCommand=false -c diff.external= -c credential.helper=`。
- **`request_review`（默认）**：
  - 免审：当前任务的 `data/ai_core/artifacts` 工作区写入、`gsuid_core` 非敏感代码只读、工作区内的 `shell=False` 隔离静态检查白名单（`python -I -m py_compile`、`python -I -m compileall`、原生 `ruff check`、`ruff format --check/--diff`）；
  - 主人单次确认码审批：`pytest` / `basedpyright` / `pyright` / `mypy` 等命令、所有自由终端命令、跨工作区文件读写及非自身 `data/` 读取。
- **`turbo`**：
  - `gsuid_core` 根层级内非敏感文件读写与非灾难性终端命令免审批；
  - **以下高危交付动作在任何模式下均强制主人单次审批与 TOCTOU 指纹复核**：本地插件安装与热加载（`coder_install_plugin`，热加载失败自动回滚）、宿主仓库 Worktree 合并（`coder_merge_worktree`，合并前强制校验原仓干净）、GitHub PR Review（`coder_github_review_pr`）与分支推送/提 PR（`coder_github_push`）。

## 工作区与核心能力

- **三种工作区模式**：
  - `plugin`：在任务 artifacts 目录零拷贝开发插件，经 `coder_install_plugin` 指纹复核后原子替换并热加载，失败自动回滚；
  - `worktree`：为已绑定 Git 仓库挂载隔离 Worktree 分支开发，完成后归档 Diff 并卸载临时工作树；
  - `scratch`：独立小项目开发与打包导出。
- **看板并发感知与历史复盘**：会话自动同步至 Kanban 与 `GsCoderRunRecord`，持久化归档 Unified Diff（Kanban 任务同时登记为 `patch` 工件）、脏文件清单与工具轨迹（`coder_inspect_board` / `coder_search_history` / `coder_inspect_run`）。
- **受控 GitHub 协同**：使用插件专属 Fine-Grained PAT（`github_pat`，默认留空）；公开 PR 可免令牌拉取审阅，远端写操作同时受 `github_write_enabled`（默认关闭）与 `allowed_github_repos` 白名单约束，并通过 `GIT_CONFIG_COUNT` 环境变量传递令牌（零 argv 暴露）。

## 私聊管理命令（仅 Master 私聊可用）

| 命令（含别名） | 说明 |
| --- | --- |
| `coder模式` / `coder模式 review` / `coder模式 turbo` | 查看权限与 `github_pat` 配置状态，或切换本地权限模式（别名：`权限` / `mode` / `perm`） |
| `coder仓库列表` | 列出已绑定授权的本地 Git 仓库（别名：`repos`） |
| `coder绑定仓库 <别名> <路径> [默认分支]` | 登记 `gsuid_core` 根层级内的 Git 仓库供 `worktree` 模式使用（别名：`bind`） |
| `coder解绑仓库 <别名>` | 解除仓库绑定（别名：`unbind`） |
| `coder清理后台` | 强制终止所有由 GsCoder 启动的后台进程树（别名：`killjobs`） |
| `coder看板 [overview\|active\|queued\|recent]` | 查看编码任务看板与并发修改态势（别名：`board`） |
| `coder历史 [关键词\|record_uid\|#序号]` | 检索或查看历史编码任务归档（别名：`history`） |

## 配置项（WebConsole → 插件配置 → GsCoder）

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `permission_mode` | `request_review` | 本地权限模式：`request_review` 或 `turbo` |
| `github_pat` | `""` | 插件专属 GitHub Fine-Grained PAT（脱敏存储）；留空时仍支持只读公开 PR |
| `github_write_enabled` | `False` | 是否允许对白名单 GitHub 仓库发起 PR Review / 推送 |
| `allowed_github_repos` | `[]` | 允许写操作的 GitHub 仓库白名单（支持 `owner/repo` 或 `owner/*`） |
| `auto_cleanup_worktree` | `True` | 合并或打包完成后是否自动卸载临时 Git Worktree |
| `default_timeout` | `120` | 前台 `coder_shell` 默认超时秒数（上限 `600`） |
| `max_output_chars` | `3600` | 单次终端输出保尾截断字符上限（完整日志落盘 `data/GsCoder/logs/`） |
| `max_read_chars` | `3600` | `coder_read_file` 单次返回字符上限 |
| `auto_discover_repo_skills` | `True` | 是否自动索引工作区内 `.agents/skills/*/SKILL.md` 目录摘要 |
| `require_verification` | `True` | 改后必验门：修改代码后未通过真实校验前阻断安装、合并、推送与打包 |
