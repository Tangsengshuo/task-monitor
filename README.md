---
author: Task Monitor contributors
---

# Task Monitor v0.2.0

Task Monitor 是 Windows 桌面任务监视器。你可以从 Codex 把任务交给 Antigravity，在原会话接着工作，也可以从 Antigravity 派单给 Codex。托盘窗口按项目和会话归集任务，显示执行进度、模型回复和投递回执。

直接运行 `agy` 的任务也会自动显示。能从命令记录确认由 Codex 派出的轮次显示「Codex → Gemini」，并归到发起聊天。每个 Codex 聊天通过 `agent-bridge` 的 `antigravity_agent` 传入自己的 `codex_thread_id`，后续派单即可续用该聊天的反重力会话。

Windows 上，监控先检查本机反重力 CLI 的登录状态。登录后，额度与积分查询使用独立的本地配置目录，个人和项目的 MCP 服务只在正常工作会话中加载。

如果登录刷新遇到临时服务错误或网络超时，监控会保留上次读取的额度，在后台依次等待 5、15、30、60 秒重试，之后每分钟重试一次。确认未登录或授权已撤销时，监控只检查本机登录状态，等你手动登录后自动恢复，不会打开浏览器或命令行窗口。

定时任务也会在投递前重试只读检查。前四次重试都失败后，每 5 分钟再检查一次，限当前时段。等待登录时每分钟检查本机状态。同一时段一旦开始投递，即使回执丢失也不会自动重发。

仓库自带 Python MCP 桥接和本地 CLI 执行器，可选接入 DSH。绑定到 Antigravity 桌面会话后可通过官方 Remote Control 网页投递。安装条件与账户配置见下文。

**DSH 派单 2.0** 随任务历史在本机记录每轮的模型、推理档位、工具、Token、进度和验收状态。需要排查时，右键点击任务列表，选择「DSH 派单分析…」。

已接入的电脑在本目录运行 `powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\Update-TaskMonitor.ps1` 即可联动更新。首次从旧版本升级请先执行 `git pull --ff-only` 获取脚本。详见[更新、离线安装和回滚](docs/dispatch-v2.md)。

![任务分组与绑定页，使用合成会话和任务](docs/bindings-demo.png)

*演示界面使用合成数据。左侧显示代理状态，中间列出同一聊天的各轮任务，右侧显示所选任务的会话绑定。*

已配置 MeoW 手机续办的用户可以在任务详情的「手机」页按聊天开启通知、筛选待回复事项和查看回执。手机端点「回复 Agent」即可让原 Codex 聊天继续。

## 安装

需要 Windows x64、Python 3.11 或更高版本（含 Tk）。双向派单使用官方 `codex.exe` 和 `agy.exe`。安装器保留独立 Codex CLI 作为备用。如果只检测到桌面应用内置的可执行文件，或未检测到 CLI，则下载并校验固定版本的官方 Windows 独立发行包。建议把仓库放在准备长期保留的目录，桌面客户端会用这个路径启动桥接进程。[Codex for Windows](https://developers.openai.com/codex/windows/) · [Antigravity CLI](https://antigravity.google/docs/cli/reference)

在仓库目录打开 PowerShell，执行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
```

脚本在当前目录创建 `.venv`，向 Codex 用户配置 `config.toml` 和 Gemini 用户配置 `.gemini\config\mcp_config.json` 注册名为 `agent-bridge` 的服务，并从两个入口检查 MCP 握手、工具列表和 CLI 路径。两个客户端已打开时，保存当前工作并重新加载对应的 MCP 服务。输出中的 `missing` 表示对应 CLI 路径仍需配置，可用 `-CodexBin`、`-AgyBin` 传入官方 exe 的绝对路径后重跑。

Windows 每次派单、额度查询和定时触发前重新查找已安装的 Codex CLI 和 agy。候选来自已配置的绝对路径、监视器安装目录、Codex 桌面包、WinGet、常用独立安装目录及系统和用户注册的 PATH。按各程序实际返回的稳定版版本号选择最高版本，同版本优先已配置路径。文件未变时复用版本检测结果。更新后可用 agent-bridge 的 `list_agents`（`probe=installed`）核对实际版本、来源和路径。检测不自动下载、不消耗模型额度。若全部候选失效，会在派单前报错。

如果已有同名服务指向其他目录，安装器会在写入前停止。完成旧库迁移后，可显式传入 `-ReplaceExisting` 切换到公开版。安装器备份原配置并保留其他 MCP 服务。可用 `-CodexConfig` 和 `-AgyConfig` 指定独立配置文件做验收；实际使用时，客户端也须加载这些配置。只看监视器界面可以跳过 MCP 注册：

```powershell
.\install.ps1 -MonitorOnly
.\.venv\Scripts\pythonw.exe .\monitor_window.pyw --mock
```

### 选装 MeoW 手机续办

默认安装只准备监视器及所选桥接功能。需要手机续办时，可在上述安装命令加 `-WithMeow` 安装接收程序，也可以在已有安装的仓库目录单独执行：

```powershell
python install_meow.py --configure
```

这条命令安装接收程序，并在本机终端提示输入自己的昵称和 API Key（隐藏输入）。若已有独立维护的接收程序，会保留现有文件及账号设置。使用离线组件包时，解压后在含 `install_meow.py` 的目录执行同一命令。[接收程序源码](extras/meow-agent-reply/) · [v0.1.2 独立组件包](https://github.com/Tangsengshuo/task-monitor/releases/download/v0.1.2/meow-agent-reply-0.1.2.zip)

## 账户和权限

- Codex 使用本机官方 CLI 已配置的模型服务。默认以 `read-only` 沙箱启动，显式指定 `mode=act` 时传入 `--dangerously-bypass-approvals-and-sandbox`，与原有桥接一致。续接的是指定 UUID 对应的聊天。
- 默认使用本机 Antigravity CLI 已配置的提供方和认证（`-AgyProvider configured`）。请在获准通过桥接投递和读取订阅额度的账户上使用。桌面会话沿用该会话已选的模型和权限。
- 要使用 Gemini API，可传 `-AgyProvider api -DesktopDelivery 0 -SubscriptionQuota 0`，并让启动桥接的客户端能读取 `GEMINI_API_KEY`。API 项目按用量计费。[Google 官方认证说明](https://antigravity.google/docs/install/) · [CLI 执行与回执](https://antigravity.google/docs/cli/headless)
- 桌面投递默认开启。绑定桌面会话后，后台通过官方 Remote Control 网页按本轮请求号领取、核对目标和空草稿，再发送一次。普通 CLI 绑定仍走 CLI。显式指定 `desktop_delivery=local_window` 可投递到本机窗口。`-DesktopDelivery 0` 关闭桌面投递。[Google 服务条款](https://antigravity.google/terms)

## 派单和查看结果

1. 在 Codex 的项目聊天中，可说「用 agent-bridge 把这道题交给 Gemini：17 × 19，只回复答案」。反向使用时，在 Antigravity 的同项目聊天中指定交给 Codex。首次回执建立绑定，后续从同一聊天派单会接续该绑定。
2. `antigravity_binding` 可查看、绑定、换绑或解除当前 Codex 聊天的目标。代理未传递发起端身份时，Codex 提供 `codex_thread_id`，Gemini 提供当前 `source_session_id` 或本次唯一 `request_id`。建议每轮使用新请求号。投递超时、回执不完整或目标忙碌时，请先核对原调用。
3. 指定模型时传提供方识别的 `model`，推理强度传 `reasoning_effort`。如需给常用模型设置档位，可在桥接进程的 `TASK_MONITOR_MODELS` 环境变量中按提供方配置 JSON 映射，例如 `{"Gemini":{"fast":"<可用模型 ID>"}}`，然后传 `tier=fast`。
4. 在监视器里展开任务组，选择一轮任务并打开「绑定」。上方是这轮任务的实际接收方，下方是未来派单使用的绑定。要切换执行 CLI 或桌面会话，选择同项目候选并确认。
5. 运行以下命令打开真实任务窗口。更多操作见[使用说明](使用说明.md)。

```powershell
.\.venv\Scripts\pythonw.exe .\monitor_window.pyw
```

独立的 `claude_agent` 使用官方 Claude Code CLI，安装时可用 `-ClaudeBin` 指定其 exe。也可以在 Antigravity 支持相应模型的提供方配置中，通过 `antigravity_agent` 指定可用模型。`parallel_agents` 接受 `jobs` 和 `max_concurrency`；每项独立调用一个 CLI，按输入顺序返回分项回执。已绑定的连续派单使用对应的单项工具。`list_agents` 的 `installed` 只检查安装，`auth` 查询支持该检查的 CLI，`serve` 向每个已安装后端发出一个实际模型请求。

默认 `reason` 模式的子任务禁止继续转派。Claude 的 reason 模式关闭工具，read 模式使用 plan，act 模式传入 `--dangerously-skip-permissions` 自动批准。Codex 的 act 传入 `--dangerously-bypass-approvals-and-sandbox`。Antigravity 的 act 传入 `--dangerously-skip-permissions` 自动批准工具请求，默认不启用 `--sandbox`，可编辑项目文件并运行终端命令，与原有桥接一致。需要终端沙箱时显式传 `sandbox: true`。[官方执行模式说明](https://antigravity.google/docs/cli/modes)

Antigravity 提供 `sandbox` 参数，各 CLI 支持 `add_dirs`。Codex 的 fast/deep 沿用默认模型并选择 low/high；Claude Code 映射到 sonnet/medium 和 opus/xhigh；Antigravity 从官方 CLI 的可用型号里匹配 Flash (Medium) 或 Pro (High)。具体模型可用 `TASK_MONITOR_MODELS` 覆盖。

DSH 是可选集成。已启用 DSH 协作插件的机器可在安装时用 `-DshManifest` 指向其现有 MCP 清单。Codex 和 Gemini 可通过 `dsh_agent` 派单、`dsh_result` 读回执。三端接入可再传 `-DshRoot` 指向兼容的 DSH 安装目录；安装器核对已启用的插件、备份并登记宿主的项目工具与反向派单入口。宿主重载后可调用 Codex 和 Antigravity。DSH 端依赖宿主插件版本。

桌面快捷方式可在安装时加 `-CreateShortcut` 创建。订阅额度采样默认开启。完整安装到默认用户配置时，安装器为 configured 提供方注册北京时间 08、13、18、23 点的五小时额度任务。每个时段最多发出一次真实模型调用。若调用前窗口已开启，任务收到 OK 后记录“窗口已开启，调用成功”；同一时段再次启动会复用已记录的结果。使用独立配置进行验收会跳过计划任务注册。旧计划仍启用时由旧计划继续执行；准备交接时，停用旧计划后运行 `.\install_agy_quota_task.ps1`。任务按窗口到期时间判断投递时机，余额显示 100% 时也遵循这个规则。读取模型列表失败会依次等待 5、15、30、60 秒后重试，最迟在本时段结束时停止。自动选择 Gemini 时优先 Nano 或 Lite，其次 Flash，同类选最低推理档。可用 `TASK_MONITOR_QUOTA_MODEL` 指定列表中的模型、`-SubscriptionQuota 0` 关闭采样和触发，或用 `.\install_agy_quota_task.ps1 -Uninstall` 移除公开版计划。

## 数据与卸载

反重力通过监控软件的 `codex_agent` 派给 Codex 时，可用当前反重力会话的 `source_session_id` 和本次派单的 `request_id`。短任务直接返回答案，长任务最多等 15 秒即返回 `accepted` 和 `bridge_delivery_id`。随后在原反重力聊天里用 `codex_result` 查询，把该编号传给 `delivery_id`。重新连接后仍能读取同一份结果。同一请求编号指向原派单。后台默认最多执行 30 分钟，可用 `execution_timeout_seconds` 缩短。

任务正文会传给目标 CLI 和该端已配置的模型服务。桥接记录默认保存在 `%APPDATA%\TaskMonitorBridge\peers.sqlite3`，包括任务正文、回执、会话 ID 和项目路径。监视器还读取本机客户端历史，并在用户主目录的 `.task-monitor\history.sqlite3` 保存展示记录；自定义 Codex 主目录时，该归档位于相应目录下。`%LOCALAPPDATA%\TaskMonitor\layout.json` 保存窗口状态。

安装器会把桥接状态目录记入客户端配置。自定义目录时，安装和启动监视器均应设置同一个绝对路径 `AGENT_BRIDGE_BINDINGS_DIR`。绑定页只连接当前安装，并核对目录和接口版本。若目录含旧桥接的 `bindings.json`，请选择独立目标目录，使用迁移命令导入旧数据。

### 从旧桥接迁移

等旧桥接的派单全部收到回执后，退出占用旧状态的桥接进程。先用 `.\install.ps1 -MonitorOnly` 准备 Python 环境；以下命令读取旧目录，默认写入 `%APPDATA%\TaskMonitorBridge`。自定义目标时给两次命令传相同的 `--target`，并在安装时设置对应的 `AGENT_BRIDGE_BINDINGS_DIR`。

```powershell
$old = Join-Path $env:APPDATA 'agent-bridge'
.\.venv\Scripts\python.exe migrate_bindings.py $old --dry-run
# 确认预检通过后执行
.\.venv\Scripts\python.exe migrate_bindings.py $old
```

旧 JSON 中只有会话 ID 时，迁移工具从该用户的 Codex 会话记录核对工作目录。迁移保留双向绑定、历史投递和回执、DSH 关联及交接游标。新旧记录冲突或仍有待回执派单时会停止。同一份源数据重复执行不会覆盖后来换绑的目标。完成后用 `.\install.ps1 -ReplaceExisting` 切换 MCP 注册，可按上文追加账户、桌面和 DSH 选项，再重载客户端。

DSH 监视数据只从显式 `DSH_HOME` 或已接入的 DSH 桥配置读取。配置 OpenCode Go 后，额度查询从环境变量或该配置引用的 `.credentials.yaml` 取得密钥，并向 OpenCode 的 HTTPS 用量接口发送认证请求。Codex 额度默认通过官方本机 CLI 查询。Antigravity 的额度面板显示订阅账户的窗口和重置时间。Gemini API 项目的用量在对应项目中查看。

卸载前关闭监视器和桥接服务，在两个客户端配置中删除指向本目录的 `agent-bridge` 条目。随后可以移除项目目录。若也要清理本地历史，再核对并清理上述桥接、归档和布局目录。安装器修改既有配置前会在同目录备份，备份可能包含其他服务的配置，应保存在本机。

## 验证

仓库附有 [Windows CI 模板](docs/ci/windows.yml)，覆盖 Python 3.11 和 3.14。需要在 GitHub 上自动测试时，将模板复制到 `.github/workflows/windows.yml` 并提交。

```powershell
.\.venv\Scripts\python.exe configure_bridge.py --check
.\.venv\Scripts\python.exe -m unittest discover -s . -p "test_monitor*.py"
.\.venv\Scripts\python.exe -m unittest discover -s bridge/router -p "test_*.py"
```

两套官方 CLI 均已安装时，还可运行 `.\.venv\Scripts\python.exe tests/verify_cli_loopback.py`。该测试在临时用户目录中启动本地模拟模型服务，检查两个方向都能取得预期回复，并核对连续两轮的会话 ID。测试还会换绑并核对新会话与原有历史，通过并行入口调用两端。如果安装了官方 Claude Code CLI，可用 `CLAUDE_BIN` 指定 exe，一起进行三端本地回环测试。

握手诊断不会发起模型请求。官方 CLI、模型服务和 Python 依赖适用各自的授权与服务条款。

## 许可证

本项目的原创代码与文档使用 [MIT 许可证](LICENSE)，版权所有 © 2026 Task Monitor contributors。官方 CLI 和第三方依赖沿用各自的许可证。
