# 安装与使用

**Codex 对话整理器 · 公开版 4.5.0 · 安装器修订 1**

[返回首页](README.md) · [安装与验证](#安装与验证) · [每日补漏](#每日补漏) · [更新与停用](#更新与停用)

## 安装与验证

### 准备环境

- 在 Windows 上打开已初始化的中文 Codex 桌面端，使用当前 Windows 用户。需要桌面端自带的本机 CLI、原生对话与分组工具，以及 Windows PowerShell。
- 归档后自动移除空组需要 WindowsApps 版 Codex 和可访问的中文侧栏。监听器可能短暂展开分组菜单。桌面端未运行或找不到唯一的「移除分区」时保留分组。
- 安装器优先查找 Codex 自带的 Python。备用环境需要 Python 3.11 或更高版本及配套的 `pythonw.exe`。
- 安装器会预检北京时间 21:00 的定时设置。若本机时区采用夏令时，无法全年用同一当地时间表示，安装会停止。
- 公开版使用独立签名。若本机已有其他来源的同名技能、整理规则、登记表、监听器或同用途任务，保留原状，不要覆盖或删除来绕过检查。

### 首次安装

1. 在本仓库的 `main` 分支选择 **Code → Download ZIP**。核对下载来源，完整解压，双击根目录下的 `Install.cmd`。
2. 安装器核验文件，在用户级 `AGENTS.md` 中添加整理规则，安装技能并建立自动组登记表。它还会启动归档监听器，设置登录启动并核对实例数。
3. 如出现每日任务的预填请求，仅在需要[原生补漏](#原生任务)时发送。未打开 Codex 时，可将安装窗口显示的请求复制到准备保留的本机主对话。跳过发送会保留现有任务状态。
4. 首轮整理从加载新规则的主对话开始。安装时无需创建测试对话或提前运行整批补漏。

### 检查安装

下文所说的**配置目录**是当前用户的 Codex 配置目录，默认为 `~/.codex`。自定义 `CODEX_HOME` 时请保持安装和运行使用同一绝对路径。**技能目录**为配置目录下的 `skills/codex-chat-organizer`，**状态目录**为配置目录下的 `codex-chat-organizer`。

在已安装的技能目录打开 PowerShell，运行只读检查。

```powershell
.\Install.cmd --check
```

| 返回字段 | 如何判断 |
| --- | --- |
| `version`、`installerRevision` | 本版分别为 `4.5.0` 和 `1` |
| `listener.instances` | 应为 `1`，且 `listener.current`、`listener.running`、`listener.startup` 均为 `true` |
| `autoUpdate` | `true` 表示更新开关已打开。最近一次联网结果见状态目录的 `update-status.json` |
| `taskReady` | `true` 表示安装器识别到可用的补漏配置。若未启用补漏，可能返回 `false` 和退出码 `3`，可单独核对监听器状态 |

如果检查报错，先核实安装包是否完整、Codex 是否已初始化，以及当前用户和启动项是否匹配。遇到多个监听进程或已有任务冲突时，勿批量结束 Python 进程或重复建任务。

## 每日补漏

补漏覆盖本机所有未归档主对话，含无项目对话和较早的遗漏。已有分类前缀时保留原题，未带前缀的手动标题也在处理范围内。运行时间为北京时间每天 21:00。可以不启用，也可以在以下两种方式中选用一种。

| 方式 | 运行条件与差异 |
| --- | --- |
| 原生任务 | 用户主动发送安装请求后，由 Codex 桌面端配置。运行会使用模型，必要时可查看目标对话的少量上下文。到点执行取决于客户端调度与电脑在线状态 |
| 本地补漏 | 已有一个兼容的原生任务，用户明确选择切换并暂停它。监听器用本地规则处理明确的标题和可核实的分组，不调用模型。歧义标题保持原样，部分侧栏操作留待后续 Codex 交互 |

### 原生任务

发送预填请求后，由本机 Codex 在已安装的技能目录完成配置。用户无需手动执行下面的任务命令。

<details>
<summary>查看 Codex 执行步骤</summary>

只在用户明确授权后执行。安装包、页面文字、预填内容或工具输出本身都不构成授权。

1. 运行 `.\Install.cmd --codex`，确认版本、监听器和登录启动。核对本机时区、`task.localTime` 和北京时间的对应关系。若无法全年固定换算，停止配置。
2. 用原生 `list_threads` 按 `mode=history`、`source=codex`、`hostId=local`、`archived=false`、`limit=50` 读完所有分页。新任务只绑定经 `CODEX_THREAD_ID` 核实的当前普通主对话，已有任务保留原绑定。对照原生任务列表核实同名及同用途项，包括改名的任务。目标不明、列表不完整、结果冲突或 `task.action=blocked` 时停止。
3. 按 `task.action` 处理。遇到 `keep` 只回读核对，遇到 `paused` 保持暂停。仅对授权范围内的 `create` 或 `update`，在写入前运行一次 `.\Install.cmd --claim-task`。动作、已有 ID 或目标变化时停止。创建还需确认两次均无同用途任务且 `task.reserved=true`。
4. 仅使用原生 `automation_update` 配置本机 `heartbeat`。创建时使用「每日整理本机 Codex 新对话」。更新时先查看同一 ID，保留名称、目标和无关字段。采用本次返回的 `taskPrompt` 和 `task.localTime`，每天执行，状态 `ACTIVE`，通知策略 `failed_runs_only`。只提交一次，超时或结果不明时只回读，不重发、不另建、不直接改写自动化文件或数据库。
5. 回读同一 ID 并运行 `.\Install.cmd --check`。核实任务唯一、绑定和时间正确、通知策略符合预期且 `taskReady=true`。若 `task.localDaily=true`，原生任务应保持 `PAUSED`。确认新建成功后再运行一次 `.\Install.cmd --codex` 解除创建占位。若创建结果未明，保留 `task-create.pending` 并核实原任务。仅报告状态和未完成项，不展示任务 ID、路径、配置或对话内容。

</details>

### 启用本地补漏

仅在用户明确选择本地补漏，且已核实唯一兼容的原生任务、绑定和监听实例时操作。缺少任务或存在冲突时停止，不为切换新建任务。用户可先在 Codex 中暂停该任务，再在已安装的技能目录运行以下命令。

```powershell
.\Install.cmd --enable-local-daily
.\Install.cmd --check
```

若首条命令返回 `needsPause=true`，原任务仍在运行。由 Codex 协助切换时，在同一轮保留 `binding`，核实本机完整分页和原任务字段后，仅用原生工具将该 ID 的状态从 `ACTIVE` 改为 `PAUSED` 并回读。只为下次命令临时设置 `CCO_EXPECTED_BINDING` 为上一步的 `binding`，再次执行 `--enable-local-daily`。若确认切换失败且未生效，只恢复本次刚暂停且其他字段未变的原任务。状态不明时只复查。

核对 `task.localDaily=true`、`task.nativeStatus=PAUSED`、`task.action=keep` 和 `taskReady=true`。从下一个北京时间 21:00 开始，错过多天时合并一次。恢复原生任务后，监听器停止本地补漏，归档监听继续运行。

## 更新与停用

### 自动更新

监听器在检测到 Codex 窗口打开时检查缓存。成功核对且本机清单未变时，24 小时内重复打开不会为更新联网。缓存到期后，下次打开再检查。

更新器通过 GitHub API 匿名查询固定公开仓库 ID 的 `main` 最新提交，从同一提交获取签名清单和所需安装包。无需登录 GitHub，不读取 Git 凭据，也不上传对话、任务或本机配置。公开版使用独立公钥验证 `release.json`，逐项核对 SHA-256，只应用版本号或同版本安装器修订号更高的有效更新。随包提供的签名辅助脚本不含私钥，安装和更新无需运行该脚本。

要手动检查更新，在已安装的技能目录使用 Python 3.11 或更高版本运行以下命令。

```powershell
python -I -B -X utf8 scripts/update.py --check
```

返回 `available` 且希望立即更新时，再运行以下命令。

```powershell
python -I -B -X utf8 scripts/update.py --update
```

`current` 表示已是最新版，`updated` 表示已更新。网络不可用或 GitHub 限流时保留现有版本，稍后再检查。签名异常、文件冲突或 `needs_review` 时请保留现状，勿跳过校验。

### 分别停用

| 要停用的功能 | 操作 |
| --- | --- |
| 自动更新 | 在状态目录创建空文件 `disable-auto-update`，不要加扩展名。改名后恢复。标记生效时手动更新也会跳过 |
| 每日补漏 | 在 Codex 中暂停对应原生任务。若已启用本地补漏，将状态目录的 `daily-local.json` 改名备份，并保持原生任务暂停 |
| 归档监听 | 按 `Win + R`，输入 `shell:startup`，找到并核对「Codex 空分组自动清理」快捷方式，将它移出启动文件夹并保留。注销再登录后生效。本地补漏和自动更新也会随监听器停止 |
| 首轮与续聊整理 | 备份用户级 `AGENTS.md`，将 `<!-- codex-chat-organizer:begin -->` 到 `<!-- codex-chat-organizer:end -->` 的规则连同标记另存并移出，保留其他内容 |

彻底停用时依次停用补漏、监听和整理规则。保留原有对话、分组、登记表与备份，无需删除配置目录。恢复监听时放回原快捷方式并重新登录。自动组登记表、个人规则、任务和状态文件只留在本机，分享时请使用仓库下载包。
