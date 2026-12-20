# Codex Auto Resume

[中文说明](README.md) · [Download ZIP](https://github.com/dinosaur144/codex-auto-resume/archive/refs/heads/main.zip) · [MIT license](LICENSE)

A Windows utility for Codex Desktop. When the last turn of a local conversation ends with a quota error, it waits for the reported reset, then sends **继续** (“Continue”) to that same thread. The interface and the resume message are in Chinese. This is an independent community project.

## Start in read-only mode

1. Run a local task in [Codex Desktop](https://openai.com/codex/) on Windows and stay signed in.
2. Install [Python 3.11 or later](https://www.python.org/downloads/windows/) with Tcl/Tk. No third-party Python dependencies are required.
3. Extract the ZIP. Double-click `start.cmd` or run `python -B monitor.py` from the extracted folder.
4. Review the task list before clicking **开始监控** (Start monitoring). The confirmation enables automatic delivery for **all** matching conversations, including earlier interruptions. The pending-only filter changes the display, not the scope.

Only enable monitoring for trusted projects. Resumed tasks consume your normal Codex allowance and may execute commands or modify files. Keep the computer awake and online. **暂停监控** (Pause) and closing the app stop new deliveries. Already queued or running work can still execute. Monitoring starts disabled on every launch.

## How it works

- The monitor checks local session records about every 12 seconds. It looks for a structured `usage_limit_exceeded` error in the latest completed turn. It skips manually interrupted turns, unrelated errors and threads without their original session log.
- It checks account limits via `account/rateLimits/read`. It waits for the latest known applicable reset plus 30 seconds. An explicit denial or a still-exhausted window blocks sending. If the lookup fails and no reset time is available, the first attempt waits an hour. Further attempts for the same turn are spaced at least an hour apart.
- It rechecks the failed turn and the queue before delivery. It uses `codex exec resume` or, if Desktop owns the active writer, `codex queue`. A queued message does not prove that work resumed. Look for **继续** and a new turn in the original conversation. If a message remains queued for two minutes, open that conversation and check it before sending anything yourself.
- Three technical failures pause that turn. After fixing the issue, select the row and click **解除暂停** (Clear pause).

## Compatibility and privacy

Tested with the Windows desktop CLI version `0.177.1`. The application expects a bundled executable under `%LOCALAPPDATA%\OpenAI\Codex\bin`. It queries `state_5.sqlite`, `thread_history_1.sqlite` and `queue_1.sqlite` in read-only mode and reads session JSONL files under the configured Codex home. It honors `CODEX_HOME` and otherwise uses `%USERPROFILE%\.codex`. Desktop updates may change these internal formats or commands.

Use the same account and data directory as Codex Desktop. Codex handles authentication and network requests. Local monitor logs, retry state and temporary diagnostics live under `%LOCALAPPDATA%\CodexResumeMonitor`. Redact identifiers, paths and conversation data before filing an [issue](https://github.com/dinosaur144/codex-auto-resume/issues). Never attach credentials, private databases or raw session logs.

## Tests

Run `python -B -m unittest discover -s tests -v` on Windows. These tests use temporary files and mocked delivery. They do not send real messages.
