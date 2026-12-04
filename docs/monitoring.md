# Configuration and monitoring

## Shared app-server

The monitor connects to the listener that runs the turns. Use a compatible version of Codex, such as 0.171.0. The monitor initializes one WebSocket per connection and uses read-only thread methods. [Codex app-server protocol](https://learn.chatgpt.com/docs/app-server#threads)

Use a trusted loopback TCP listener or a private Unix socket directory. The monitor connects directly, without authentication headers. For a Unix socket, start the listener and connect Codex as follows.

```bash
mkdir -p -m 700 "$HOME/.codex-notify-sockets"
codex app-server --listen "unix://$HOME/.codex-notify-sockets/app-server.sock"
codex --remote "unix://$HOME/.codex-notify-sockets/app-server.sock"
```

Set `app_server.endpoint` to the expanded absolute socket path, such as `unix:///home/alice/.codex-notify-sockets/app-server.sock`. The endpoint is required. The legacy `app_server.enabled` setting is ignored.

## Starting the monitor and reading logs

Run `python3 main.py` from the project directory to see `INFO`, `WARNING`, and `ERROR` messages. Use `--debug` to also see live thread states, recognized waiting flags, and history check starts, retries, terminal turns, and exits.

```bash
python3 main.py
python3 main.py --debug
python3 main.py --debug 2>> monitor.log
```

Monitor logs and configuration errors go to standard error. Each entry starts with a local ISO 8601 timestamp with milliseconds and a time zone offset, followed by `[notify]`, the log level, and the diagnostic message.

```text
2026-11-21T20:53:47.900+09:00 [notify] DEBUG Thread status changed: state=active waiting_flags=['waitingOnUserInput'] thread_id='thread-123'
2026-11-21T20:53:48.123+09:00 [notify] INFO Slack notification sent thread_id='thread-123' turn_id='turn-456' notification_type='completion'
2026-11-21T20:53:48.210+09:00 [notify] ERROR Telegram delivery failed (RuntimeError) thread_id='thread-789' notification_type='action_required'
```

Use `thread_id` to follow history checks and lookup failures for a thread. Use `turn_id` to narrow completion and exclusion logs to one turn. IDs appear when available. Action-required delivery logs identify the thread, and each delivery result names the destination and records the notification type. Debug logs include diagnostic state and IDs. Notification text and destination credentials stay out of delivery and debug logs.

A completion that still has a missing or invalid timestamp or item summary at the end of the retry window produces a warning with both IDs. With `app_server.on_lookup_failure` set to `error`, it produces an error instead.

## Action-required notifications

During a turn, the monitor watches `activeFlags` in live `thread/status/changed` events. In Codex 0.171.0, `waitingOnUserInput` signals a Plan mode question. `waitingOnApproval` can signal an MCP input request or a permission approval, including for commands and file changes. [Codex event handling](https://github.com/openai/codex/blob/rust-v0.171.0/codex-rs/app-server/src/bespoke_event_handling.rs#L875-L998)

The monitor sends `🔔 Codex CLI - Action required` to the enabled Telegram and Slack destinations. The message includes the waiting state, project information when enabled, and a configured thread link. Respond or approve in the original Codex thread.

Each flag alerts once while it stays active. Once it clears, a later occurrence can alert again. Metadata lookups run alongside history checks. If the flags change during a lookup, the monitor sends one message for the newly observed flags that are still active when the lookup finishes.

## Goal notifications

Live `thread/goal/updated` events generate `Goal completed` for `complete` and `Goal interrupted` for `blocked`, `usageLimited`, or `budgetLimited`. The message includes the state, the Goal statement, configured project information, and any configured thread link. If `notification.include_output` is enabled and the event identifies a turn, the monitor waits up to 30 seconds for its final response in history. The notification still goes out if the response is unavailable.

Each stop state alerts once per period of Goal execution. Resuming a Goal lets it alert again. Pausing or deleting a Goal resumes ordinary completion notifications for turns that start afterward. The monitor suppresses `Task done` for Goal turns, including turns whose second-resolution timestamps leave their association with a Goal ambiguous. `Action required` alerts also work during Goals.

While a Goal is active, the monitor sends `Goal idle` once per thread and turn after the most recent turn is confirmed as completed in history and the thread has been idle for `notification.goal_idle_seconds`. The timer starts at the first live idle event and keeps running while history catches up. If confirmation comes after the deadline, the monitor evaluates the notification as soon as history confirms the turn. The message includes the configured idle time and uses the same project, optional turn output, thread link, destination, and exclusion settings as other Goal notifications. Delivery logs use `notification_type='goal_idle'`.

A transition to active, system error, or unloaded cancels the pending idle alert. A Goal stop, pause, deletion, or replacement also cancels it. After reconnecting, a fresh live idle event starts a new timer. The monitor remembers which turns already generated idle alerts across reconnects.

At delivery time the monitor checks the latest turn in history, the stored Goal, and the thread status reported by the app-server. If adjacent turns share a second and their identities are unclear, the monitor waits for history that identifies the turn for the current idle interval. A live turn ID, when available, helps match that interval to history.

The app-server must enable `features.goals` to send Goal events. When the Goal API is disabled or unsupported, ordinary turns still generate notifications.

## Notification filters

The monitor confirms a turn's result using `thread/turns/list` and evaluates successfully completed turns for notification regardless of their duration. It uses the text from the persisted user messages and the last non-commentary assistant message in the summary. Formatting, truncation, thread links, and destination settings use the same configuration keys as v1. See [config.example.json](../config.example.json) for the full set of options.

The monitor suppresses turn completion, action-required, and Goal notifications from sub-agent threads. It identifies a sub-agent by a non-empty `parentThreadId` string or a `subAgent` key in the `source` object. With an omitted or null parent ID, the monitor uses a recognized non-sub-agent source to establish ordinary thread status. Ordinary forks remain eligible under the usual notification filters. [Codex Thread schema](https://github.com/openai/codex/blob/rust-v0.171.0/codex-rs/app-server-protocol/schema/typescript/v2/Thread.ts), [Codex SessionSource schema](https://github.com/openai/codex/blob/rust-v0.171.0/codex-rs/app-server-protocol/schema/typescript/v2/SessionSource.ts)

When `thread/read` leaves the thread type unknown, the monitor checks for an exact thread ID match in `thread/list`. The working directory must agree when both responses include it. A sub-agent marker also takes precedence when the monitor retrieves a matching list entry for another metadata check.

| Setting | Default | Behavior |
| --- | --- | --- |
| `notification.excluded_project_paths` | `[]` | Suppresses exact working-directory matches after expanding `~` and normalizing paths. |
| `notification.goal_idle_seconds` | `30` | Idle wait for an active Goal after a successful turn. Use a positive finite number of seconds, including fractions, or `0` to disable the alert. |
| `app_server.skip_ephemeral` | `true` | Suppresses known ephemeral threads. Completion notifications require readable history even when this filter is disabled. |
| `app_server.skip_archived` | `true` | Suppresses archived threads. Archive membership requires an exact thread ID match in `thread/list`. |
| `app_server.on_lookup_failure` | `notify` | If the working directory, sub-agent status, an enabled filter state, or the Goal state for a turn is unknown, `notify` logs a warning and proceeds, `skip` suppresses the notification, and `error` suppresses it and logs an error. Monitoring continues. A confirmed exclusion takes precedence. |
| `app_server.timeout_seconds` | `1.5` | Timeout for connection setup and each app-server request. |
| `notification.timeout_seconds` | `10` | HTTP timeout for each enabled destination. |

Telegram and Slack send independently, so a failure on one leaves the other delivery running. Each eligible notification is attempted once per enabled destination. Delivery failures are logged.

## History and reconnects

- A `thread/status/changed` event triggers a check when a thread becomes idle, unloads, or reports a system error. The check includes turns completed in or after the first observed `active` second. Further `active` updates preserve that starting second. If the monitor saw no `active` state, the check looks back 30 seconds from the second it received the status event.
- The initial connection checks threads from `thread/loaded/list` for completions since process startup, with a maximum lookback of 30 seconds from the connection second. Reconnects check currently loaded threads, previously known threads, and pending checks starting at the later of the disconnection detection second and 30 seconds before reconnection. The connection cutoff also applies to status-triggered checks, including unfinished checks and ongoing `active` states carried across a disconnect.
- The monitor requires `status=completed` and uses `completedAt` to include turns that finished at or after the cutoff, regardless of when they started. It excludes completions before the monitoring process started. Codex reports timestamps to the second, so a completion in the startup second can fall outside the cutoff. [Codex Turn schema](https://github.com/openai/codex/blob/rust-v0.171.0/codex-rs/app-server-protocol/schema/typescript/v2/Turn.ts)
- A check keeps its cutoff through queueing and retries. Overlapping checks on the same connection keep the earlier cutoff. The monitor rechecks history for up to 30 seconds from the first lookup when a completion has yet to appear, when signals overlap, when a status arrives without a preceding `active` state, and during initial connection and reconnect checks.
- The monitor uses `thread/goal/get` at startup and after reconnecting. It checks stored Goal state when new turn completions become visible because history can arrive before Goal updates. Codex can also broadcast stored Goal state when a client resumes a thread. A stop update with no turn ID and a timestamp from before the connection contributes to turn classification. The monitor retains live stop updates and continues waiting for their results across reconnects within the original deadline.
- A disconnect cancels pending waiting-state lookups and clears the observed flags. Action-required notifications resume when the new connection receives live waiting flags.
- Reconnect delays increase from 1 second to a maximum of 30 seconds and reset after a successful loaded-thread check. A thread that starts and unloads entirely during a disconnect can be missed.
- Completion deduplication uses the pair of thread ID and turn ID in memory for the lifetime of the process. Use a single monitor per set of destinations. Stopping the monitor clears its deduplication state, and restarting establishes a new startup cutoff.
