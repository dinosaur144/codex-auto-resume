# Codex Auto Resume

[中文说明](README.md) · [Download ZIP](https://github.com/dinosaur144/codex-auto-resume/archive/refs/heads/main.zip) · [MIT license](LICENSE)

A Windows utility for Codex Desktop. When the last turn of a local conversation ends with a quota error, it waits for the reported reset, then sends **继续** (“Continue”) to that same thread. The interface and the resume message are in Chinese. This is an independent community project.

## Start in read-only mode

1. Run a local task in [Codex Desktop](https://openai.com/codex/) on Windows and stay signed in.
2. Install [Python 3.11 or later](https://www.python.org/downloads/windows/) with Tcl/Tk. No third-party Python dependencies are required.
3. Extract the ZIP. Double-click `start.cmd` or run `python -B monitor.py` from the extracted folder.
4. Review the task list before clicking **开始监控** (Start monitoring). The confirmation enables automatic delivery for **all** matching conversations, including earlier interruptions. The pending-only filter changes the display, not the scope.

Only enable monitoring for trusted projects. Resumed tasks consume your normal Codex allowance and may execute commands or modify files. Keep the computer awake and online. **暂停监控** (Pause) and closing the app stop new deliveries. Already queued or running work can still execute. Monitoring starts disabled on every launch.

## Five-hour reset alerts and optional messages

Local alerts are on by default. Leave **5 小时额度刷新提醒** checked to hear a sound and see a popup after the monitor observes a rollover, even if the previous allowance was only partly used. The first reading establishes a baseline. Alerts work while auto-resume is off and send no messages.

**开启自动发送** is a separate opt-in. Select a dedicated, trusted conversation if no previous target exists. Check the target before confirming. If the standalone five-hour helper is active, **接管自动发送** requests a stop and waits for it to release its lock. Both tools share a thread folder, an account digest, the last attempt time and a lock under `%LOCALAPPDATA%\CodexFiveHour`. The independent helper remains active until stopped or taken over.

The optional message uses Beijing time and the format **X日X时开启5小时额度**. It runs as a user request and may consume allowance and resume work in the target thread. The app checks for 0% usage, two moving five-hour deadlines about 15 seconds apart and eligibility for both ordinary and weekly usage. This is an estimate. It prioritizes pending resumes, skips queued targets and shutdown countdowns, and records each attempt before submission to avoid repeats for five hours. A queued message does not confirm a new window.

Select **停止自动发送** to stop just these messages. Pausing monitoring or closing the app also stops built-in sending. It cannot run when the computer is off. Re-enabling the option checks the current window. See [OpenAI usage rules](https://help.openai.com/en/articles/20001516-managing-usage-with-gpt-6-astra-in-chatgpt-and-codex).

## Optional shutdown after completion

Check **所有任务完成后关机** before starting monitoring or while monitoring is on. The option starts off every time. View-only mode cannot shut down the PC. Keep Codex Desktop and this window open. Leave the standalone shutdown monitor closed.

The monitor registers current work and checks every 20 minutes. Even if the computer starts idle, it waits for the first scheduled check. Running work, active subtasks, pending approvals, quota waits, resumes, queued messages, unfinished goals and unreadable state block shutdown. Resolve failures and interruptions observed during monitoring. Only local Codex work is covered. Save work in other applications.

When the checks pass, a 60-second warning appears. The monitor checks again before requesting a normal Windows shutdown without forcing applications closed. Press **Esc** in the window or clear the checkbox to cancel shutdown and keep auto-resume running. Pausing or closing the window also clears the option. Re-enable it if you restart Desktop.

While enabled, the app requests that Windows stay awake and allows the display to turn off. It builds the read-only `StatusProbe.cs` in a temporary directory with the Windows .NET Framework compiler and checks local Desktop threads, goals (`goals_1.sqlite`), queue and turn history. These checks send no chat messages. Missing dependencies or incompatible interfaces prevent shutdown.

## How it works

- The monitor checks local session records about every 12 seconds. It looks for a structured `usage_limit_exceeded` error in the latest completed turn. It skips manually interrupted turns, unrelated errors and threads without their original session log.
- It checks account limits via `account/rateLimits/read`. It waits for the latest known applicable reset plus 30 seconds. An explicit denial or a still-exhausted window blocks sending. If the lookup fails and no reset time is available, the first attempt waits an hour. Further attempts for the same turn are spaced at least an hour apart.
- It rechecks the failed turn and the queue before delivery. It uses `codex exec resume` or, if Desktop owns the active writer, `codex queue`. A queued message does not prove that work resumed. Look for **继续** and a new turn in the original conversation. If a message remains queued for two minutes, open that conversation and check it before sending anything yourself.
- Three technical failures pause that turn. After fixing the issue, select the row and click **解除暂停** (Clear pause).

## Compatibility and privacy

Tested with the Windows desktop CLI version `0.177.1`. The application expects a bundled executable under `%LOCALAPPDATA%\OpenAI\Codex\bin`. It queries `state_5.sqlite`, `thread_history_1.sqlite` and `queue_1.sqlite` in read-only mode and reads session JSONL files under the configured Codex home. It honors `CODEX_HOME` and otherwise uses `%USERPROFILE%\.codex`. Desktop updates may change these internal formats or commands.

Use the same account and data directory as Codex Desktop. Codex handles authentication and network requests. Local monitor logs, retry state and temporary diagnostics live under `%LOCALAPPDATA%\CodexResumeMonitor`. Redact identifiers, paths and conversation data before filing an [issue](https://github.com/dinosaur144/codex-auto-resume/issues). Never attach credentials, private databases or raw session logs.

## Tests

Run `python -B -m unittest discover -s tests -v` on Windows. These tests use temporary files and mocks. They never send real messages or shut down the computer.
