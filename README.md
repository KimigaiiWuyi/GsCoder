> [!NOTE]
> 本 README 由 AI 生成。

# GsCoder

让 [GsCore](https://github.com/Genshin-bots/gsuid_core) 的 AI 能在聊天里写插件、改本地代码仓库和审查 GitHub PR。需要 `gsuid_core >= 0.12.4`、Python `>= 3.11`，并在 Core 中启用 AI 功能。

默认仅允许 Bot 主人（Master）调用；也可以在 WebConsole（或私聊命令）动态切换为允许所有人调用（保存即时生效，非主人的任务会强制隔离在其各自的工作区内）。

## 能做什么

- **写新插件并热加载**：AI 在独立目录写好 GsCore 插件、跑完检查，主人确认后直接安装到 `plugins/` 并热加载；若加载报错会自动回滚。
- **改本地仓库代码**：每次任务都会切出独立的临时 Git Worktree 分支改代码、跑测试，确认无误再合回原分支，不会直接改乱原工作区。
- **审 PR 与推代码**：可直接拉取公开的 GitHub PR 做只读代码审查；配好 Token 和仓库白名单后，也能推送分支、提 PR 或提交 Review 意见。
- **写小项目与翻历史**：支持在临时目录写独立脚本并打包导出。每次任务的改动 Diff 和执行记录都会留档，方便后续排查。

## 安装与使用

进入 GsCore 项目的 `gsuid_core/plugins` 目录克隆仓库，然后重启 GsCore（或发送 `core重启`）：

```shell
git clone https://github.com/KimigaiiWuyi/GsCoder.git
```

装好后不用记工具名，直接用主人账号跟 Bot 说需求就行（例如「帮我写个插件……」「修一下某个插件的报错」「帮我看看这个 PR」），框架会自动交给内置的编码代理或只读审查代理。

源码运行的 `gsuid_core` 本身以及 `plugins/` 下已有的 Git 插件仓库会自动识别（私聊发 `coder仓库列表` 可查看）；如果有其他放在 `gsuid_core` 根目录下的 Git 仓库，再用 `coder绑定仓库` 手动登记。

## 权限与安全

> [!WARNING]
> GsCoder 直接在宿主机起子进程跑命令，只限制路径与环境变量，**不是容器沙箱**。一旦批准执行某条命令或切到 `turbo` 模式，子进程就拥有与当前 Python 进程相同的系统权限，审批前请核对命令内容。

核心配置文件、密钥、`.env`、数据库文件以及 `GsCoder` 自身目录始终禁止读写，路径也不会越出 `gsuid_core` 根目录。本地运行分两种模式：

- **`request_review`（默认）**：写当前任务的临时工作区、读普通源码、跑基础语法检查和 `ruff` 免审批；跑 `pytest`、执行其他终端命令或跨目录读写，都需要主人在私聊里输入确认码放行。
- **`turbo`**：在 `gsuid_core` 根目录内读写非敏感文件、跑常规终端命令免审批，适合自己高频改代码时开。

不管在哪种模式下，**安装热加载插件、合并回原仓库、向 GitHub 推送分支或提交 PR Review** 这几步都仅限主人操作且必须单次确认。若将调用范围设为 `all_users`，非主人用户只能在自身任务的独立 `scratch` 工作区写代码、跑静态语法检查或只读审阅公开 PR，无法读取他人工作区、宿主机目录或他人历史记录。

## 私聊命令

管理命令仅限主人私聊 Bot 使用（前缀 `coder` 也可换成 `gscoder`）：

| 命令 | 说明 |
| --- | --- |
| `coder模式 [review\|turbo\|master\|all]` | 查看当前权限与 GitHub 状态，或切换本地权限模式 / 调用用户范围 |
| `coder仓库列表` | 查看已识别或绑定的本地 Git 仓库 |
| `coder绑定仓库 <别名> <路径> [默认分支]` | 手动登记 `gsuid_core` 根目录下的其他 Git 仓库 |
| `coder解绑仓库 <别名>` | 解除手动绑定的仓库 |
| `coder看板 [overview\|active\|queued\|recent]` | 查看正在运行或最近的编码任务 |
| `coder历史 [关键词\|record_uid\|#序号]` | 搜索历史任务，或查看单次任务的改动摘要 |
| `coder清理后台` | 结束 GsCoder 启动的所有后台子进程 |

子命令也支持英文别名：`mode`、`repos`、`bind`、`unbind`、`board`、`history`、`killjobs`。

## 配置说明

在 **WebConsole → 插件配置 → GsCoder** 中修改，平时只需留意这几项：

- **调用范围（`access_scope`）**：默认 `master_only`（仅主人可调用），改为 `all_users` 保存后立即生效，无需重启。
- **GitHub 远端操作**：只看公开 PR 不用填。要读私有仓、推代码或交 PR Review，请填入建议仅限单仓权限的 Fine-Grained PAT（`github_pat`），开启 `github_write_enabled`，并在 `allowed_github_repos` 里填好仓库白名单（如 `owner/repo` 或 `owner/*`）。
- **改后必验（`require_verification`）**：默认开启。改过代码后必须先跑通一次测试或语法检查，才允许打包、安装、合并或推送。
- 命令超时、单次读写字符上限、完成后自动清理临时 Worktree 等保持默认即可，按需在控制台里改。

## 开源协议

[GPL-3.0-or-later](./LICENSE)
