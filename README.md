# Codex Auto Resume

Windows 桌面端的 Codex 自动续跑助手。任务因额度用尽而中断时，助手会等待重置，在原会话发送一次「继续」，并检查是否出现新一轮记录。

[下载源码 ZIP](https://github.com/dinosaur144/codex-auto-resume/archive/refs/heads/main.zip) · [English](README.en.md) · [MIT](LICENSE)

**首次启动只查看，不发送。** 开启后会处理所有符合条件的本地会话，包括此前中断的任务。「只看待处理」只改变列表显示范围。续跑会使用当前登录账号的额度，并可能继续执行原任务中的命令或文件修改。仅在信任这些任务和工作目录时开启。

## 快速开始

1. 在 Windows 上安装并登录 [Codex 桌面端](https://openai.com/codex/)，先运行一次本地任务。
2. 安装 [Python 3.11 或更高版本](https://www.python.org/downloads/windows/)，保留 Tcl/Tk 组件。无需安装第三方 Python 包。
3. 解压 ZIP，双击 `start.cmd`。也可在解压目录用 PowerShell 运行 `python -B monitor.py`。
4. 检查会话列表和两个额度窗口。确认所有待处理任务都可以继续后，点击「开始监控」，在弹窗中确认。看到「自动续跑中」才表示已启用。

保持电脑唤醒并联网。可以最小化助手。暂停或关闭窗口会停止新的自动发送，已启动或已经入队的任务仍可能执行。每次打开助手都需要手动开启监控。

## 什么时候发送

| 检测结果 | 处理方式 |
| --- | --- |
| 最新一轮的结构化错误为 `usage_limit_exceeded` | 记录会话和失败轮次，核对额度与重置时间 |
| 存在多个已耗尽的窗口 | 等待最晚的已知重置时间，再留 30 秒缓冲 |
| 接口明确返回不可用或窗口仍显示用尽 | 继续查询，不发送 |
| 查询失败且无可用的重置时间 | 从中断起等满一小时，之后同一轮最多每小时尝试一次 |
| 已有排队消息，或原会话已经开始新一轮 | 跳过本次发送 |
| 手动中断、正常结束、其他错误或缺少原日志 | 只显示状态，不自动续跑 |
| 同一轮累计 3 次技术失败 | 暂停该轮。排除故障后选中该行，点击「解除暂停」 |

程序约每 12 秒扫描一次。监控中有待处理任务时，通常每 2 分钟查询额度，空闲时约每 10 分钟查询。接口暂时不可用时，会保留尚未过期的已知限制。工具不会增加额度，也不会自动购买额度。

## 怎样判断是否成功

助手通过本机 `codex exec resume` 恢复原会话。若桌面端已持有该会话的写入权，助手会改用 `codex queue` 排队。它不会操作鼠标、键盘或剪贴板。

**已入队**只说明消息正在等待处理。若两分钟后仍未取走，请打开对应的 Codex 对话，检查排队消息，避免重复发送。确认续跑成功时，请核对原对话中是否出现「继续」、是否开始新一轮，以及最后一条回复。进程退出或队列清空本身不能证明任务目标已完成。

## 兼容性与隐私

- 独立社区项目，未获 OpenAI 官方背书。界面和发送的「继续」均为中文。针对 Windows 上的 Codex Desktop 开发，测试所用的桌面内置 CLI 为 `0.177.1`。
- 使用 `%LOCALAPPDATA%\OpenAI\Codex\bin` 下的桌面程序，通过 `account/rateLimits/read` 查询额度。会话来自 `CODEX_HOME` 或默认的 `%USERPROFILE%\.codex`。使用前请确认桌面端与助手指向同一账号和数据目录。
- 只读查询 `state_5.sqlite`、`thread_history_1.sqlite`、`queue_1.sqlite` 以及会话 JSONL。不同 Codex 版本的表结构、命令或错误格式可能变化。原日志缺失时，历史库只能用于展示。
- 运行记录、重试状态和诊断文件位于 `%LOCALAPPDATA%\CodexResumeMonitor`。助手使用 Codex 已有的登录状态，无需在代码中填写密钥。查询额度和恢复任务需要 Codex 联网。
- 提交 [Issue](https://github.com/dinosaur144/codex-auto-resume/issues) 时，请提供 Windows、Python 和 Codex 版本、错误类型与复现步骤。请勿上传原始日志、会话内容、数据库、账号标识或密钥。

## 本地测试

在 Windows 上从仓库根目录执行

~~~powershell
python -B -m unittest discover -s tests -v
~~~

测试使用临时目录和模拟会话，不会向真实任务发送消息。首次运行失败时，可用 `python -B monitor.py` 在终端查看报错。

## 许可

[MIT License](LICENSE) · Copyright 2026 dinosaur144
