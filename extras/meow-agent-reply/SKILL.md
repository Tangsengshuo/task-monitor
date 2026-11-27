---
name: meow-agent-reply
description: 在 Windows 上通过 MeoW 发送用户要求的可回复通知，由共享接收程序将手机回复送回原 Codex 聊天。
---

# MeoW 手机续办

首次安装在 Task Monitor 仓库根目录执行 `python install_meow.py --configure`，按提示在本机输入自己的 MeoW 昵称和 API Key。安装位置为当前用户的 `$CODEX_HOME/skills/meow-agent-reply`，未设置 CODEX_HOME 时使用 `~/.codex`。在监视器任务详情的「手机」页按聊天开启续办。

接收程序入口为本技能下的 `scripts/shared_receiver.py`。用 `python <入口> check` 离线检查当前 Windows 用户的配置。昵称和 DPAPI 密文保存在登录用户的本地设置目录。请让用户在终端中输入密钥。

用户明确要求发送可回复通知时，调用 `python <入口> notify --thread-id <原聊天 UUID> --task-id <完成事件 UUID> --title <标题> --message <摘要>`，使用独立参数传值。同一事件复用同一编号，用 `python <入口> status --task-id <完成事件 UUID>` 查询状态。所有聊天共用接收程序，由它领取回复并送入指定聊天；发送端不另行轮询。监视器已自动发送的事件只查状态。

原聊天收到以 `[MeoW 消息ID]` 开头的输入时，执行其后的用户要求并在该聊天答复。
