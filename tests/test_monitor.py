import asyncio
import json
import logging
import socket
import tempfile
import threading
import time
import unittest
from collections import Counter
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

from websockets.asyncio.server import serve, unix_serve
from websockets.exceptions import ConnectionClosedOK

from app_server import AppServerError, ConnectionLost, Settings, WebSocketClient
from main import MonitorFormatter
from monitor import Monitor
from notifications import Notifier


USER_INPUT = "waitingOnUserInput"
APPROVAL = "waitingOnApproval"


def completion(turn_id, *, status="completed", started_at=None, completed_at=None, duration=60_000):
    return {
        "id": turn_id,
        "status": status,
        "startedAt": started_at,
        "completedAt": completed_at,
        "durationMs": duration,
        "items": [
            {"type": "userMessage", "content": [{"type": "text", "text": "request " + turn_id}]},
            {"type": "agentMessage", "text": "response " + turn_id},
        ],
    }


def goal_snapshot(thread_id, status, created_at, updated_at=None, objective="Finish the migration"):
    return {
        "threadId": thread_id, "status": status, "objective": objective,
        "createdAt": created_at, "updatedAt": created_at if updated_at is None else updated_at,
    }


class Fixture:
    def __init__(self):
        self.clients = asyncio.Queue()
        self.requests = Counter()
        self.loaded_pages = [[]]
        self.histories = {}
        self.metadata = {}
        self.deferred = {}

    async def serve(self, connection):
        async for raw in connection:
            request = json.loads(raw)
            method = request["method"]
            self.requests[method] += 1
            if method == "initialized":
                await self.clients.put(connection)
                continue
            params = request["params"]
            try:
                result = {"result": self.answer(method, params)}
            except AppServerError as exc:
                code = -32601 if str(exc) == "Method not found" else -32600
                result = {"error": {"code": code, "message": str(exc)}}
            response = json.dumps({"id": request["id"], **result})
            queue = self.deferred.get((method, params.get("threadId")))
            if queue is not None:
                queue.put_nowait(response)
                continue
            try:
                await connection.send(response)
            except ConnectionClosedOK:
                return

    def answer(self, method, params):
        if method == "initialize":
            return {"userAgent": "codex-fixture"}
        if method == "thread/loaded/list":
            index = int(params.get("cursor", 0))
            return self.page(self.loaded_pages, index)
        thread_id = params["threadId"] if "threadId" in params else params["includedThreadIds"][0]
        properties = self.metadata.get(thread_id, {})
        cwd = properties.get("cwd", "/projects/example")
        if method == "thread/turns/list":
            if properties.get("history_unavailable"):
                raise AppServerError("ephemeral threads do not support thread/turns/list")
            if params["itemsView"] != "summary" or params["sortDirection"] != "desc":
                raise AssertionError(f"unexpected history params {params}")
            index = int(params.get("cursor", 0))
            return self.page(self.histories.get(thread_id, [[]]), index)
        if method == "thread/read":
            if properties.get("read_failure"):
                raise AppServerError("private information from the server")
            return {"thread": {
                "id": thread_id, "cwd": cwd, "ephemeral": properties.get("ephemeral", False),
                "status": properties.get("status", {"type": "idle"}),
                **properties.get("read_lineage", {"parentThreadId": None, "source": "cli"}),
            }}
        if method == "thread/list":
            if properties.get("list_missing"):
                return {"data": []}
            if "list_rows" in properties:
                return {"data": properties["list_rows"]}
            matches = params["archived"] == properties.get("archived", False)
            row = {"id": thread_id, "cwd": cwd, **properties.get("list_lineage", {"source": "cli"})}
            return {"data": [row] if matches else []}
        if method == "thread/goal/get":
            if "goal_failure" in properties:
                raise AppServerError(properties["goal_failure"])
            return {"goal": properties.get("goal")}
        raise AssertionError(f"unexpected request {method}")

    @staticmethod
    def page(pages, index):
        if isinstance(pages[index], AppServerError):
            raise pages[index]
        return {"data": pages[index], "nextCursor": str(index + 1) if index + 1 < len(pages) else None}

    @staticmethod
    async def status(client, thread_id, state, *flags):
        status = {"type": state}
        if state == "active":
            status["activeFlags"] = list(flags)
        await client.send(json.dumps({
            "method": "thread/status/changed", "params": {"threadId": thread_id, "status": status},
        }))

    async def goal(self, client, thread_id, goal, turn_id=None, *, persist=True):
        if persist:
            self.metadata.setdefault(thread_id, {})["goal"] = goal
        method = "thread/goal/updated" if goal else "thread/goal/cleared"
        params = {"threadId": thread_id}
        if goal:
            params.update(goal=goal, turnId=turn_id)
        await client.send(json.dumps({"method": method, "params": params}))


class MonitorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = Fixture()
        self.messages = asyncio.Queue()
        self.monitor = None
        self.startup = time.time() - 20
        self.addCleanup(patch.stopall)
        patch("monitor.POLL_INTERVAL", 0.02).start()
        patch("monitor.HISTORY_TIMEOUT", 1).start()
        self.send = patch("notifications.send_slack", side_effect=self.record_delivery).start()
        self.logger = logging.getLogger("notify")
        patch.object(self.logger, "handlers", [logging.NullHandler()]).start()
        patch.object(self.logger, "propagate", False).start()

    def record_delivery(self, _config, message, _timeout):
        self.loop.call_soon_threadsafe(self.messages.put_nowait, message)

    def create_monitor(self, endpoint, *, notification=None, server_overrides=None, telegram=None):
        self.loop = asyncio.get_running_loop()
        settings = Settings.from_config({
            "endpoint": endpoint, "timeout_seconds": 0.15, **(server_overrides or {}),
        })
        notifier = Notifier({
            "slack": {"enabled": True}, "telegram": telegram or {}, "notification": notification or {},
        })
        self.monitor = Monitor(settings, WebSocketClient(settings), notifier, self.startup)
        return self.monitor

    @asynccontextmanager
    async def running_monitor(self, *, unix=None, **options):
        if unix is None:
            server = serve(self.fixture.serve, "127.0.0.1", 0)
        else:
            server = unix_serve(self.fixture.serve, path=unix)
        async with server as listener:
            endpoint = (
                "unix://" + str(unix) if unix is not None
                else f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}"
            )
            monitor = self.create_monitor(endpoint, **options)
            task = asyncio.create_task(monitor.run())
            try:
                yield await asyncio.wait_for(self.fixture.clients.get(), 3)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

    async def wait_for(self, check):
        async def wait():
            while not check():
                await asyncio.sleep(0.01)
        await asyncio.wait_for(wait(), 4)

    def recent(self, turn_id, **kwargs):
        return completion(turn_id, completed_at=time.time(), **kwargs)

    async def test_sends_input_and_approval_alerts_before_completion(self):
        options = {"thread_url_template": "codex://threads/{thread_id}"}
        input_label = "Waiting for user input"
        approval_label = "Waiting for approval or MCP input"
        cases = (
            ("input", (USER_INPUT,), input_label),
            ("approval", (APPROVAL,), approval_label),
            ("both", (APPROVAL, USER_INPUT), f"{input_label}\n{approval_label}"),
        )
        async with self.running_monitor(notification=options) as client:
            await self.wait_for(lambda: self.monitor.loading is None)
            created_at = int(self.startup) + 2
            for thread_id, flags, labels in cases:
                with self.subTest(thread_id=thread_id):
                    await self.fixture.goal(client, thread_id, goal_snapshot(thread_id, "active", created_at))
                    self.fixture.histories[thread_id] = [[completion(thread_id, status="inProgress")]]
                    await self.fixture.status(client, thread_id, "active", *flags)
                    self.assertEqual(
                        await asyncio.wait_for(self.messages.get(), 1),
                        f"🔔 Codex CLI - Action required\n\n{labels}\n\n"
                        f"📁 Project: example\n📂 Path: /projects/example\n\n🔗 Thread: codex://threads/{thread_id}",
                    )
            self.assertEqual(self.fixture.requests["thread/goal/get"], 0)
            self.fixture.histories["both"] = [[self.recent("both", duration=59_999)]]
            await self.fixture.goal(client, "both", goal_snapshot("both", "complete", created_at, created_at + 1), "both")
            await self.fixture.status(client, "both", "idle")
            self.assertIn("✅ Codex CLI - Goal completed", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 4)

    async def test_all_goal_stop_states_and_normal_turns(self):
        created_at = int(self.startup) + 2
        stopped_at = created_at + 3
        options = {"title": "Monitor", "include_input": False, "max_output_length": 10,
                   "thread_url_template": "codex://threads/{thread_id}"}
        async with self.running_monitor(notification=options) as client:
            for state in ("complete", "blocked", "usageLimited", "budgetLimited"):
                with self.subTest(state=state):
                    await self.fixture.goal(client, state, goal_snapshot(state, "active", created_at))
                    await self.fixture.goal(client, state, goal_snapshot(state, state, created_at, stopped_at), "goal")
                    goal_turn = completion("goal", started_at=created_at, completed_at=stopped_at)
                    same_second = completion("ambiguous", started_at=stopped_at, completed_at=stopped_at + 1)
                    normal = completion("normal", started_at=stopped_at + 1, completed_at=stopped_at + 2)
                    self.fixture.histories[state] = [[normal, same_second, goal_turn]]
                    await self.fixture.status(client, state, "idle")
                    messages = [await asyncio.wait_for(self.messages.get(), 2) for _ in range(2)]
                    done = next(message for message in messages if "Task done" in message)
                    goal_message = next(message for message in messages if "Goal " in message)
                    self.assertIn("response …", done)
                    label = "Goal completed\n\nState: " if state == "complete" else "Goal interrupted\n\nReason: "
                    self.assertIn("Monitor - " + label + state, goal_message)
                    self.assertIn("Project: example\n📂 Path: /projects/example", goal_message)
                    self.assertIn("🎯 Goal:\nFinish th…", goal_message)
                    self.assertIn("📋 Result:\nresponse …", goal_message)
                    self.assertIn(f"Thread: codex://threads/{state}", goal_message)
        self.assertEqual(self.send.call_count, 8)

    async def test_idle_goal_uses_websocket_history_and_configured_destinations(self):
        options = {"goal_idle_seconds": 0.05, "timeout_seconds": 7}
        with patch("notifications.send_telegram") as telegram, self.assertLogs("notify", "INFO") as logs:
            async with self.running_monitor(notification=options, telegram={"enabled": True}) as client:
                await self.fixture.goal(client, "thread", goal_snapshot("thread", "active", int(self.startup) + 2))
                self.fixture.histories["thread"] = [[self.recent("turn")]]
                await self.fixture.status(client, "thread", "idle")
                message = await asyncio.wait_for(self.messages.get(), 1)
            self.assertIn("the thread has been idle for 0.05 seconds.", message)
            telegram.assert_called_once_with({"enabled": True}, message, 7)
            self.send.assert_called_once_with({"enabled": True}, message, 7)
        self.assertEqual(sum(record.notification_type == "goal_idle" for record in logs.records
                             if hasattr(record, "notification_type")), 2)

    async def test_history_before_goal_stop_defers_classification(self):
        thread_id = "thread"
        created_at = int(self.startup) + 2
        stopped_at = created_at + 2
        active = goal_snapshot(thread_id, "active", created_at)
        self.fixture.metadata[thread_id] = {"goal": active}
        self.fixture.loaded_pages = [[thread_id]]
        snapshot = self.fixture.deferred["thread/goal/get", thread_id] = asyncio.Queue()
        self.fixture.histories[thread_id] = [[
            completion("normal", started_at=stopped_at + 1, completed_at=stopped_at + 2),
            completion("goal", started_at=created_at - 2, completed_at=stopped_at),
        ]]
        async with self.running_monitor() as client:
            await client.send(await asyncio.wait_for(snapshot.get(), 1))
            await self.wait_for(lambda: self.fixture.requests["thread/turns/list"] >= 2)
            self.assertTrue(self.messages.empty())
            self.assertFalse(self.monitor.processed)
            stopped = goal_snapshot(thread_id, "complete", created_at, stopped_at)
            await self.fixture.goal(client, thread_id, stopped, "goal")
            messages = [await asyncio.wait_for(self.messages.get(), 1) for _ in range(2)]
            self.assertTrue(any("Goal completed" in message and "response goal" in message for message in messages))
            self.assertTrue(any("Task done" in message and "response normal" in message for message in messages))
        self.assertEqual(self.send.call_count, 2)

    async def test_goal_turn_id_matches_history_already_read_during_metadata_lookup(self):
        thread_id = "thread"
        created_at = int(self.startup) + 2
        turn = completion("goal", started_at=created_at + 2, completed_at=created_at + 3)
        self.fixture.histories[thread_id] = [[turn]]
        metadata = self.fixture.deferred["thread/read", thread_id] = asyncio.Queue()
        async with self.running_monitor() as client:
            await self.wait_for(lambda: self.monitor.loading is None)
            await self.fixture.status(client, thread_id, "idle")
            turn_metadata = await asyncio.wait_for(metadata.get(), 1)
            await self.fixture.goal(client, thread_id, goal_snapshot(thread_id, "complete", created_at), "goal")
            await client.send(turn_metadata)
            await client.send(await asyncio.wait_for(metadata.get(), 1))
            self.assertIn("Goal completed", await asyncio.wait_for(self.messages.get(), 1))
            await self.wait_for(lambda: (thread_id, "goal") in self.monitor.processed)
        self.assertEqual(self.send.call_count, 1)

    async def test_history_preceding_all_live_goal_updates_uses_the_persisted_goal(self):
        thread_id = "thread"
        self.fixture.loaded_pages = [[thread_id]]
        created_at = int(self.startup) + 2
        stopped = goal_snapshot(thread_id, "complete", created_at, created_at + 1)
        async with self.running_monitor() as client:
            await self.wait_for(lambda: thread_id in self.monitor.goals)
            self.fixture.metadata[thread_id] = {"goal": stopped}
            self.fixture.histories[thread_id] = [[
                completion("goal", started_at=created_at, completed_at=created_at + 1),
            ]]
            await self.wait_for(lambda: (thread_id, "goal") in self.monitor.processed)
            await self.monitor.notifier.drain()
            self.assertTrue(self.messages.empty())
            await self.fixture.goal(client, thread_id, stopped, "goal")
            self.assertIn("Goal completed", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 1)

    async def test_live_stop_wins_over_in_flight_snapshot_and_only_live_updates_notify(self):
        thread_id = "thread"
        created_at = int(self.startup) + 2
        active = goal_snapshot(thread_id, "active", created_at)
        self.fixture.loaded_pages = [[thread_id]]
        self.fixture.metadata[thread_id] = {"goal": active}
        snapshot = self.fixture.deferred["thread/goal/get", thread_id] = asyncio.Queue()
        async with self.running_monitor(notification={"include_output": False}) as client:
            stale = await asyncio.wait_for(snapshot.get(), 1)
            stopped = goal_snapshot(thread_id, "complete", created_at, created_at + 1)
            await self.fixture.goal(client, thread_id, stopped)
            await client.send(stale)
            self.assertIn("Goal completed", await asyncio.wait_for(self.messages.get(), 1))
            self.fixture.histories[thread_id] = [[
                completion("normal", started_at=created_at + 2, completed_at=created_at + 3),
            ]]
            self.assertIn("request normal", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 2)

    async def test_clear_before_initial_snapshot_preserves_the_possible_goal_period(self):
        thread_id = "thread"
        created_at = int(self.startup) + 2
        self.fixture.loaded_pages = [[thread_id]]
        self.fixture.metadata[thread_id] = {"goal": goal_snapshot(thread_id, "active", created_at)}
        snapshot = self.fixture.deferred["thread/goal/get", thread_id] = asyncio.Queue()
        async with self.running_monitor() as client:
            stale = await asyncio.wait_for(snapshot.get(), 1)
            await self.fixture.goal(client, thread_id, None)
            await self.wait_for(lambda: thread_id in self.monitor.goals)
            cleared_at = int(time.time())
            self.fixture.histories[thread_id] = [[
                completion("after-clear", started_at=cleared_at + 1, completed_at=cleared_at + 2),
                completion("before-clear", started_at=created_at, completed_at=cleared_at),
            ]]
            await client.send(stale)
            self.assertIn("request after-clear", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 1)

    async def test_resume_clear_snapshot_without_a_goal_does_not_suppress_a_turn(self):
        thread_id = "thread"
        self.fixture.histories[thread_id] = [[self.recent("normal", started_at=int(self.startup) + 2)]]
        async with self.running_monitor() as client:
            await self.fixture.goal(client, thread_id, None)
            await self.fixture.status(client, thread_id, "idle")
            self.assertIn("request normal", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 1)

    async def test_resume_snapshot_of_a_goal_stopped_before_startup_does_not_alert(self):
        thread_id = "thread"
        created_at = int(self.startup) - 3
        stopped = goal_snapshot(thread_id, "complete", created_at, created_at + 1)
        self.fixture.histories[thread_id] = [[self.recent("normal", started_at=int(self.startup) + 2)]]
        async with self.running_monitor() as client:
            await self.fixture.goal(client, thread_id, stopped)
            await self.fixture.status(client, thread_id, "idle")
            self.assertIn("request normal", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 1)

    async def test_goal_boundary_can_be_recovered_for_turns_with_duration_but_no_start_time(self):
        thread_id = "thread"
        created_at = int(self.startup) + 2
        stopped_at = created_at + 2
        stopped = goal_snapshot(thread_id, "complete", created_at, stopped_at)
        self.fixture.loaded_pages = [[thread_id]]
        self.fixture.metadata[thread_id] = {"goal": stopped}
        self.fixture.histories[thread_id] = [[
            completion("normal", completed_at=stopped_at + 4, duration=1_000),
            completion("ambiguous", completed_at=stopped_at + 1, duration=1_000),
        ]]
        async with self.running_monitor():
            self.assertIn("request normal", await asyncio.wait_for(self.messages.get(), 1))
            await self.wait_for(lambda: len(self.monitor.processed) == 2)
        self.assertEqual(self.send.call_count, 1)

    async def test_pause_clear_and_resume_allow_normal_turns_between_execution_periods(self):
        created_at = int(self.startup) + 2
        thread_id = "thread"
        options = {"include_output": False, "include_project": False, "truncate_enabled": False}
        async with self.running_monitor(notification=options) as client:
            await self.fixture.goal(client, thread_id, goal_snapshot(thread_id, "active", created_at))
            await self.fixture.goal(client, thread_id, goal_snapshot(thread_id, "paused", created_at, created_at + 1))
            self.fixture.histories[thread_id] = [[
                completion("paused", started_at=created_at + 2, completed_at=created_at + 3),
                completion("active", started_at=created_at, completed_at=created_at + 1),
            ]]
            await self.fixture.status(client, thread_id, "idle")
            self.assertIn("request paused", await asyncio.wait_for(self.messages.get(), 1))
            await self.fixture.goal(client, thread_id, goal_snapshot(thread_id, "active", created_at, created_at + 4))
            await self.fixture.goal(client, thread_id, None)
            await self.wait_for(lambda: self.monitor.goals[thread_id].goal is None)
            cleared_at = self.monitor.goals[thread_id].periods[-1].end
            self.fixture.histories[thread_id] = [[
                completion("cleared", started_at=cleared_at + 1, completed_at=cleared_at + 2),
                completion("before-clear", started_at=created_at + 5, completed_at=cleared_at),
            ]]
            await self.fixture.status(client, thread_id, "idle")
            self.assertIn("request cleared", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 2)

    async def test_goal_updates_deduplicate_until_resumed(self):
        thread_id = "thread"
        created_at = int(self.startup) + 2
        first_stop = goal_snapshot(thread_id, "blocked", created_at, created_at + 1)
        second_stop = goal_snapshot(thread_id, "blocked", created_at, created_at + 4)
        options = {"include_output": False, "include_project": False, "truncate_enabled": False}
        async with self.running_monitor(notification=options) as client:
            await self.wait_for(lambda: self.monitor.loading is None)
            await self.fixture.goal(client, thread_id, first_stop, "goal")
            await self.fixture.goal(client, thread_id, first_stop, "goal")
            await self.fixture.goal(client, thread_id, {**first_stop, "updatedAt": created_at + 2})
            message = await asyncio.wait_for(self.messages.get(), 1)
            self.assertIn("Reason: blocked\n\n🎯 Goal:\nFinish the migration", message)
            self.assertNotIn("Project:", message)
            self.assertNotIn("Result:", message)
            await self.fixture.goal(client, thread_id, goal_snapshot(thread_id, "active", created_at))
            await self.fixture.goal(client, thread_id, first_stop, "goal")
            await self.fixture.goal(client, thread_id, goal_snapshot(thread_id, "active", created_at, created_at + 3))
            await self.fixture.goal(client, thread_id, second_stop, "goal-2")
            self.assertEqual(await asyncio.wait_for(self.messages.get(), 1), message)
            await self.fixture.goal(client, thread_id, second_stop, "goal-2")
            await self.wait_for(lambda: not self.monitor.goal_notifications)
            self.assertEqual(self.fixture.requests["thread/turns/list"], 0)
        self.assertEqual(self.send.call_count, 2)

    async def test_resumed_goal_renotifies_when_history_reveals_the_next_stop_first(self):
        thread_id = "thread"
        created_at = int(self.startup) + 2
        first_stop = goal_snapshot(thread_id, "blocked", created_at, created_at + 1)
        resumed = goal_snapshot(thread_id, "active", created_at, created_at + 2)
        second_stop = goal_snapshot(thread_id, "blocked", created_at, created_at + 3)
        async with self.running_monitor(notification={"include_output": False}) as client:
            await self.fixture.goal(client, thread_id, first_stop, "first")
            self.assertIn("Goal interrupted", await asyncio.wait_for(self.messages.get(), 1))
            self.fixture.metadata[thread_id]["goal"] = second_stop
            self.fixture.histories[thread_id] = [[
                completion("second", started_at=created_at + 2, completed_at=created_at + 3),
            ]]
            await self.fixture.status(client, thread_id, "idle")
            await self.wait_for(lambda: (thread_id, "second") in self.monitor.processed)
            await self.fixture.goal(client, thread_id, resumed)
            await self.fixture.goal(client, thread_id, second_stop, "second")
            self.assertIn("Goal interrupted", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 2)

    async def test_live_stop_notifies_when_history_already_shows_a_replacement_goal(self):
        thread_id = "thread"
        created_at = int(self.startup) + 2
        first = goal_snapshot(thread_id, "active", created_at, objective="First objective")
        replacement = goal_snapshot(thread_id, "active", created_at + 5, objective="Replacement")
        stopped = {**first, "status": "complete", "updatedAt": created_at + 2}
        async with self.running_monitor(notification={"include_output": False}) as client:
            await self.fixture.goal(client, thread_id, first, "first")
            await self.wait_for(lambda: thread_id in self.monitor.goals)
            self.fixture.metadata[thread_id]["goal"] = replacement
            self.fixture.histories[thread_id] = [[
                completion("between", started_at=created_at + 3, completed_at=created_at + 4),
                completion("first", started_at=created_at, completed_at=created_at + 2),
            ]]
            await self.fixture.status(client, thread_id, "idle")
            await self.wait_for(lambda: (thread_id, "first") in self.monitor.processed)
            self.assertTrue(self.messages.empty())
            await self.fixture.goal(client, thread_id, stopped, "first", persist=False)
            messages = [await asyncio.wait_for(self.messages.get(), 1) for _ in range(2)]
            self.assertTrue(any("Goal completed" in message and "First objective" in message for message in messages))
            self.assertTrue(any("Task done" in message and "request between" in message for message in messages))
        self.assertEqual(self.send.call_count, 2)

    async def test_delayed_clear_does_not_end_a_replacement_goal_already_in_history(self):
        thread_id = "thread"
        created_at = int(self.startup) + 2
        first = goal_snapshot(thread_id, "active", created_at)
        replacement = goal_snapshot(thread_id, "active", created_at + 3)
        async with self.running_monitor() as client:
            await self.fixture.goal(client, thread_id, first)
            await self.wait_for(lambda: thread_id in self.monitor.goals)
            self.fixture.metadata[thread_id]["goal"] = replacement
            await self.fixture.status(client, thread_id, "idle")
            await self.wait_for(lambda: self.monitor.goals[thread_id].goal.created_at == created_at + 3)
            await self.fixture.goal(client, thread_id, None, persist=False)
            await self.fixture.goal(client, thread_id, None, persist=False)
            await self.fixture.goal(client, thread_id, replacement, persist=False)
            await self.fixture.status(client, thread_id, "active", USER_INPUT)
            self.assertIn("Action required", await asyncio.wait_for(self.messages.get(), 1))
            self.assertEqual(self.monitor.goals[thread_id].active_since, created_at + 3)
        self.assertEqual(self.send.call_count, 1)

    async def test_goal_result_waits_for_the_matching_final_response(self):
        thread_id = "thread"
        created_at = int(self.startup) + 2
        finished = completion("goal", completed_at=created_at + 1)
        finished["items"] = [{"type": "agentMessage", "phase": "commentary", "text": "progress"}]
        self.fixture.histories[thread_id] = [[self.recent("unrelated")], [finished]]
        async with self.running_monitor() as client:
            await self.wait_for(lambda: self.monitor.loading is None)
            await self.fixture.goal(client, thread_id, goal_snapshot(thread_id, "complete", created_at), "goal")
            await self.wait_for(lambda: self.fixture.requests["thread/turns/list"] >= 4)
            self.assertTrue(self.messages.empty())
            finished["items"].append({"type": "agentMessage", "phase": "final_answer", "text": "final response"})
            message = await asyncio.wait_for(self.messages.get(), 1)
            self.assertIn("📋 Result:\nfinal response", message)
            self.assertNotIn("unrelated", message)
            self.assertNotIn("progress", message)
        self.assertEqual(self.send.call_count, 1)

    async def test_goal_result_timeout_and_unavailable_history_send_available_details(self):
        created_at = int(self.startup) + 2
        self.fixture.metadata["unavailable"] = {"history_unavailable": True}
        deferred = self.fixture.deferred["thread/turns/list", "timeout"] = asyncio.Queue()
        async with self.running_monitor() as client:
            await self.wait_for(lambda: self.monitor.loading is None)
            for thread_id, turn_id in (("unavailable", "goal"), ("timeout", "goal"), ("missing-id", None)):
                await self.fixture.goal(client, thread_id, goal_snapshot(
                    thread_id, "usageLimited", created_at, objective=thread_id,
                ), turn_id)
            await asyncio.wait_for(deferred.get(), 1)
            messages = [await asyncio.wait_for(self.messages.get(), 2) for _ in range(3)]
            self.assertCountEqual(
                [message.split("🎯 Goal:\n")[1] for message in messages], ["unavailable", "timeout", "missing-id"],
            )
            self.assertTrue(all("Goal interrupted" in message for message in messages))
            self.assertGreater(self.fixture.requests["thread/turns/list"], 2)
        self.assertEqual(self.send.call_count, 3)

    async def test_goal_delivers_to_both_destinations_with_configured_timeout(self):
        options = {"timeout_seconds": 2, "include_output": False}
        telegram = {"enabled": True, "bot_token": "test", "chat_id": "test"}
        with patch("notifications.send_telegram") as send_telegram:
            async with self.running_monitor(notification=options, telegram=telegram) as client:
                goal = goal_snapshot("thread", "complete", int(self.startup) + 2)
                await self.fixture.goal(client, "thread", goal)
                message = await asyncio.wait_for(self.messages.get(), 1)
                await self.monitor.notifier.drain()
            send_telegram.assert_called_once_with(telegram, message, 2)
        self.send.assert_called_once_with({"enabled": True}, message, 2)

    async def test_goal_result_and_deduplication_survive_reconnection(self):
        thread_id = "thread"
        created_at = int(self.startup) + 2
        stopped_at = created_at + 2
        self.fixture.loaded_pages = [[thread_id]]
        self.fixture.metadata[thread_id] = {"goal": goal_snapshot(thread_id, "active", created_at)}
        with patch("monitor.HISTORY_TIMEOUT", 3):
            async with self.running_monitor() as client:
                await self.wait_for(lambda: self.fixture.requests["thread/goal/get"] == 1)
                stopped = goal_snapshot(thread_id, "blocked", created_at, stopped_at)
                await self.fixture.goal(client, thread_id, stopped, "goal")
                await self.wait_for(lambda: bool(self.monitor.goal_notifications))
                await client.close()
                await self.wait_for(lambda: self.monitor.disconnected_at is not None)
                self.fixture.histories[thread_id] = [[
                    completion("normal", started_at=stopped_at + 1, completed_at=self.monitor.disconnected_at),
                    completion("goal", started_at=created_at, completed_at=stopped_at, status="interrupted"),
                ]]
                reconnected = await asyncio.wait_for(self.fixture.clients.get(), 3)
                await self.wait_for(lambda: self.fixture.requests["thread/goal/get"] == 2)
                await self.fixture.goal(reconnected, thread_id, stopped, "goal")
                messages = [await asyncio.wait_for(self.messages.get(), 1) for _ in range(2)]
                self.assertTrue(any("Goal interrupted" in message and "response goal" in message for message in messages))
                self.assertTrue(any("Task done" in message and "response normal" in message for message in messages))
        self.assertEqual(self.send.call_count, 2)

    async def test_reconnect_stop_snapshot_classifies_turns_without_sending_a_goal_alert(self):
        thread_id = "thread"
        created_at = int(self.startup) + 2
        self.fixture.loaded_pages = [[thread_id]]
        self.fixture.metadata[thread_id] = {"goal": goal_snapshot(thread_id, "active", created_at)}
        async with self.running_monitor() as client:
            await self.wait_for(lambda: thread_id in self.monitor.goals)
            await client.close()
            await self.wait_for(lambda: self.monitor.disconnected_at is not None)
            stopped_at = self.monitor.disconnected_at
            self.fixture.metadata[thread_id]["goal"] = goal_snapshot(thread_id, "complete", created_at, stopped_at)
            self.fixture.histories[thread_id] = [[
                completion("normal", started_at=stopped_at + 1, completed_at=stopped_at + 2),
                completion("goal", started_at=created_at, completed_at=stopped_at),
            ]]
            reconnected = await asyncio.wait_for(self.fixture.clients.get(), 3)
            self.assertIn("request normal", await asyncio.wait_for(self.messages.get(), 1))
            await self.wait_for(lambda: (thread_id, "goal") in self.monitor.processed)
            await self.fixture.goal(reconnected, thread_id, self.fixture.metadata[thread_id]["goal"])
            await self.fixture.status(reconnected, thread_id, "active", USER_INPUT)
            self.assertIn("Action required", await asyncio.wait_for(self.messages.get(), 1))
            await self.monitor.notifier.drain()
        self.assertEqual(self.send.call_count, 2)

    async def test_goal_resumed_during_disconnect_can_notify_the_same_stop_again(self):
        thread_id = "thread"
        created_at = int(self.startup) + 2
        self.fixture.loaded_pages = [[thread_id]]
        async with self.running_monitor(notification={"include_output": False}) as client:
            await self.fixture.goal(client, thread_id, goal_snapshot(thread_id, "blocked", created_at), "first")
            self.assertIn("Goal interrupted", await asyncio.wait_for(self.messages.get(), 1))
            await client.close()
            self.fixture.metadata[thread_id]["goal"] = goal_snapshot(thread_id, "active", created_at, created_at + 1)
            reconnected = await asyncio.wait_for(self.fixture.clients.get(), 3)
            await self.wait_for(lambda: self.monitor.goals[thread_id].notification_goal.status == "active")
            await self.fixture.goal(
                reconnected, thread_id, goal_snapshot(thread_id, "blocked", created_at, created_at + 2), "second",
            )
            self.assertIn("Goal interrupted", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 2)

    async def test_live_stop_with_turn_id_can_follow_a_matching_goal_snapshot(self):
        thread_id = "thread"
        created_at = int(self.startup) + 2
        stopped = goal_snapshot(thread_id, "blocked", created_at, created_at + 1)
        self.fixture.loaded_pages = [[thread_id]]
        self.fixture.metadata[thread_id] = {"goal": stopped}
        async with self.running_monitor(notification={"include_output": False}) as client:
            await self.wait_for(lambda: thread_id in self.monitor.goals)
            await self.fixture.goal(client, thread_id, stopped, "goal")
            self.assertIn("Goal interrupted", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 1)

    async def test_live_stop_without_turn_id_can_follow_a_fresh_goal_snapshot(self):
        thread_id = "thread"
        stopped = goal_snapshot(thread_id, "blocked", int(time.time()))
        self.fixture.loaded_pages = [[thread_id]]
        self.fixture.metadata[thread_id] = {"goal": stopped}
        async with self.running_monitor() as client:
            await self.wait_for(lambda: thread_id in self.monitor.goals)
            await self.fixture.goal(client, thread_id, stopped)
            self.assertIn("Goal interrupted", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 1)

    async def test_disabled_or_unsupported_goal_api_allows_normal_turns_under_error_policy(self):
        self.fixture.loaded_pages = [["disabled", "unsupported", "legacy-unsupported"]]
        self.fixture.metadata = {
            "disabled": {"goal_failure": "goals feature is disabled"},
            "unsupported": {"goal_failure": "Method not found"},
            "legacy-unsupported": {"goal_failure": "Invalid request: unknown variant `thread/goal/get`, expected ..."},
        }
        self.fixture.histories = {thread_id: [[self.recent(thread_id)]] for thread_id in self.fixture.metadata}
        async with self.running_monitor(server_overrides={"on_lookup_failure": "error"}):
            messages = [await asyncio.wait_for(self.messages.get(), 1) for _ in range(3)]
            self.assertCountEqual([message.split("request ")[1].splitlines()[0] for message in messages],
                                  ["disabled", "unsupported", "legacy-unsupported"])
        self.assertEqual(self.send.call_count, 3)

    async def test_transient_goal_lookup_failure_recovers_on_next_turn(self):
        thread_id = "thread"
        self.fixture.metadata[thread_id] = {"goal_failure": "private Goal lookup failure"}
        self.fixture.histories[thread_id] = [[self.recent("first")]]
        async with self.running_monitor(server_overrides={"on_lookup_failure": "error"}) as client:
            await self.wait_for(lambda: self.monitor.loading is None)
            await self.fixture.status(client, thread_id, "idle")
            await self.wait_for(lambda: (thread_id, "first") in self.monitor.processed)
            self.assertTrue(self.messages.empty())
            self.fixture.metadata[thread_id].clear()
            self.fixture.histories[thread_id][0].insert(0, self.recent("second"))
            await self.fixture.status(client, thread_id, "idle")
            self.assertIn("request second", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 1)

    async def test_suppresses_repeated_flags_until_each_resolves(self):
        async with self.running_monitor() as client:
            await self.fixture.status(client, "thread", "active", USER_INPUT)
            self.assertIn("Waiting for user input", await asyncio.wait_for(self.messages.get(), 1))
            await self.fixture.status(client, "thread", "active", USER_INPUT, USER_INPUT)
            await self.fixture.status(client, "thread", "active", USER_INPUT, APPROVAL, "unknownFlag")
            message = await asyncio.wait_for(self.messages.get(), 1)
            self.assertIn("Waiting for approval", message)
            self.assertNotIn("Waiting for user input", message)
            await self.fixture.status(client, "thread", "active", APPROVAL)
            await self.fixture.status(client, "thread", "active", USER_INPUT, APPROVAL)
            message = await asyncio.wait_for(self.messages.get(), 1)
            self.assertIn("Waiting for user input", message)
            self.assertNotIn("Waiting for approval", message)
            await self.fixture.status(client, "thread", "active")
            await self.fixture.status(client, "thread", "active", APPROVAL)
            self.assertIn("Waiting for approval", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 4)
        self.assertEqual(self.fixture.requests["thread/read"], 4)

    async def test_combines_new_flags_during_a_lookup_while_history_is_pending(self):
        history = asyncio.Queue()
        self.fixture.loaded_pages = [["thread"] + [f"other-{index}" for index in range(7)]]
        for thread_id in self.fixture.loaded_pages[0]:
            self.fixture.deferred["thread/turns/list", thread_id] = history
        metadata = self.fixture.deferred["thread/read", "thread"] = asyncio.Queue()
        with patch("monitor.HISTORY_TIMEOUT", 5):
            async with self.running_monitor(server_overrides={"timeout_seconds": 5}) as client:
                for _ in self.fixture.loaded_pages[0]:
                    await asyncio.wait_for(history.get(), 1)
                await self.fixture.status(client, "thread", "active", USER_INPUT)
                response = await asyncio.wait_for(metadata.get(), 1)
                await self.fixture.status(client, "thread", "active", APPROVAL, USER_INPUT)
                await self.wait_for(lambda: self.monitor.waiting_flags.get("thread") == {USER_INPUT, APPROVAL})
                await client.send(response)
                message = await asyncio.wait_for(self.messages.get(), 1)
                self.assertIn("Waiting for user input\nWaiting for approval", message)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual(self.fixture.requests["thread/read"], 1)

    async def test_omits_flags_that_resolve_during_a_lookup(self):
        metadata = self.fixture.deferred["thread/read", "thread"] = asyncio.Queue()
        async with self.running_monitor(server_overrides={"timeout_seconds": 3}) as client:
            for remaining in ((APPROVAL,), ()):
                await self.fixture.status(client, "thread", "active", USER_INPUT, APPROVAL)
                response = await asyncio.wait_for(metadata.get(), 1)
                state = "active" if remaining else "idle"
                await self.fixture.status(client, "thread", state, *remaining)
                await self.wait_for(lambda: self.monitor.waiting_flags.get("thread", set()) == set(remaining))
                await client.send(response)
                await self.wait_for(lambda: not self.monitor.action_checks)
            message = await asyncio.wait_for(self.messages.get(), 1)
            self.assertIn("Waiting for approval", message)
            self.assertNotIn("Waiting for user input", message)
            await self.fixture.status(client, "thread", "active", USER_INPUT)
            await client.send(await asyncio.wait_for(metadata.get(), 1))
            self.assertIn("Waiting for user input", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 2)

    async def test_malformed_active_status_does_not_clear_a_pending_flag(self):
        metadata = self.fixture.deferred["thread/read", "thread"] = asyncio.Queue()
        async with self.running_monitor(server_overrides={"timeout_seconds": 3}) as client:
            await self.fixture.status(client, "thread", "active", USER_INPUT)
            response = await asyncio.wait_for(metadata.get(), 1)
            await client.send(json.dumps({
                "method": "thread/status/changed",
                "params": {"threadId": "thread", "status": {"type": "active", "activeFlags": None}},
            }))
            await client.send(response)
            self.assertIn("Waiting for user input", await asyncio.wait_for(self.messages.get(), 1))
            await self.fixture.status(client, "thread", "active", USER_INPUT)
            await self.fixture.status(client, "thread", "active", USER_INPUT, APPROVAL)
            await client.send(await asyncio.wait_for(metadata.get(), 1))
            message = await asyncio.wait_for(self.messages.get(), 1)
            self.assertIn("Waiting for approval", message)
            self.assertNotIn("Waiting for user input", message)
        self.assertEqual(self.send.call_count, 2)

    async def test_reconnect_cancels_lookups_and_uses_only_live_waiting_events(self):
        self.fixture.loaded_pages = [["thread"]]
        self.fixture.histories["thread"] = [[completion("ongoing", status="inProgress")]]
        self.fixture.metadata["thread"] = {"status": {"type": "active", "activeFlags": [USER_INPUT, APPROVAL]}}
        async with self.running_monitor(server_overrides={"timeout_seconds": 3}) as client:
            await self.wait_for(lambda: self.fixture.requests["thread/turns/list"] >= 1)
            self.assertEqual(self.fixture.requests["thread/read"], 0)
            self.assertEqual(self.send.call_count, 0)

            await self.fixture.status(client, "thread", "active", USER_INPUT)
            self.assertIn("Waiting for user input", await asyncio.wait_for(self.messages.get(), 1))
            metadata = self.fixture.deferred["thread/read", "thread"] = asyncio.Queue()
            await self.fixture.status(client, "thread", "active", USER_INPUT, APPROVAL)
            await asyncio.wait_for(metadata.get(), 1)
            check = self.monitor.action_checks["thread"]
            rpc = self.monitor.rpc
            await client.close()
            await self.wait_for(lambda: not self.monitor.action_checks and not self.monitor.pending_actions)
            self.assertTrue(check.done())
            self.assertFalse(rpc.pending)
            history_count = self.fixture.requests["thread/turns/list"]

            reconnected = await asyncio.wait_for(self.fixture.clients.get(), 3)
            await self.wait_for(lambda: self.fixture.requests["thread/turns/list"] > history_count)
            self.assertEqual(self.fixture.requests["thread/read"], 2)
            self.assertEqual(self.send.call_count, 1)
            del self.fixture.deferred["thread/read", "thread"]
            await self.fixture.status(reconnected, "thread", "active", USER_INPUT, APPROVAL)
            message = await asyncio.wait_for(self.messages.get(), 1)
            self.assertIn("Waiting for user input\nWaiting for approval", message)
        self.assertEqual(self.send.call_count, 2)

    async def test_action_alerts_apply_project_archive_and_ephemeral_filters(self):
        self.fixture.metadata = {
            "excluded": {"cwd": "/projects/hidden", "list_missing": True},
            "archived": {"archived": True},
            "ephemeral": {"ephemeral": True},
        }
        options = {"excluded_project_paths": ["/projects/hidden/"], "thread_url_template": "codex://{thread_id}"}
        async with self.running_monitor(notification=options) as client:
            for thread_id in ("excluded", "archived", "ephemeral", "allowed"):
                await self.fixture.status(client, thread_id, "active", APPROVAL)
            await self.wait_for(lambda: len(self.monitor.waiting_flags) == 4 and not self.monitor.action_checks)
            self.assertIn("codex://allowed", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 1)

    async def test_either_sub_agent_marker_suppresses_every_notification(self):
        markers = {"parent": {"parentThreadId": "main"}, "source": {"source": {"subAgent": None}}}
        events = ("completion", "input", "approval", "complete", "blocked", "goal_idle")
        self.fixture.metadata = {
            f"{marker}-{event}": {"read_lineage": lineage}
            for marker, lineage in markers.items() for event in events
        }
        expected = set(self.fixture.metadata)
        created_at = int(self.startup) + 2
        with self.assertLogs("notify", "INFO") as logs, patch("notifications.send_telegram") as telegram:
            async with self.running_monitor(
                notification={"goal_idle_seconds": 0.05, "include_output": False}, telegram={"enabled": True},
            ) as client:
                await self.wait_for(lambda: self.monitor.loading is None)
                for marker in markers:
                    for event in events:
                        thread_id = f"{marker}-{event}"
                        if event in ("input", "approval"):
                            flag = USER_INPUT if event == "input" else APPROVAL
                            await self.fixture.status(client, thread_id, "active", flag)
                        elif event in ("complete", "blocked"):
                            goal = goal_snapshot(thread_id, event, created_at)
                            await self.fixture.goal(client, thread_id, goal, "goal-turn")
                        else:
                            if event == "goal_idle":
                                goal = goal_snapshot(thread_id, "active", created_at)
                                await self.fixture.goal(client, thread_id, goal)
                            self.fixture.histories[thread_id] = [[self.recent("turn")]]
                            await self.fixture.status(client, thread_id, "idle")
                await self.wait_for(lambda: {
                    record.thread_id for record in logs.records
                    if record.getMessage() == "Skipped notification due to sub-agent thread"
                } == expected)
        self.send.assert_not_called()
        telegram.assert_not_called()
        self.assertEqual(self.fixture.requests["thread/list"], 0)

    async def test_parent_and_ordinary_fork_notify_while_sub_agent_is_excluded(self):
        self.fixture.metadata = {
            "child": {"read_lineage": {"parentThreadId": "parent"}},
            "fork": {"read_lineage": {"forkedFromId": "parent", "source": "cli"}},
        }
        parent_read = self.fixture.deferred["thread/read", "parent"] = asyncio.Queue()
        self.fixture.histories = {
            thread_id: [[self.recent(thread_id)]] for thread_id in ("parent", "child", "fork")
        }
        async with self.running_monitor(
            server_overrides={"on_lookup_failure": "error", "timeout_seconds": 1},
        ) as client:
            await self.fixture.status(client, "parent", "idle")
            response = await asyncio.wait_for(parent_read.get(), 1)
            for thread_id in ("child", "fork"):
                await self.fixture.status(client, thread_id, "idle")
            await self.wait_for(lambda: ("child", "child") in self.monitor.processed)
            self.assertIn("request fork", await asyncio.wait_for(self.messages.get(), 1))
            await client.send(response)
            self.assertIn("request parent", await asyncio.wait_for(self.messages.get(), 1))
        self.assertEqual(self.send.call_count, 2)

    async def test_sub_agent_lookup_uses_matching_list_row_before_applying_failure_policy(self):
        self.fixture.metadata = {
            "listed-child": {"read_lineage": {"parentThreadId": None}, "list_lineage": {"source": {"subAgent": None}}},
            "listed-root": {"read_lineage": {"parentThreadId": None}},
            "other-id-child": {"read_lineage": {}, "list_rows": [{"id": "child", "parentThreadId": "parent"}]},
            "other-id-root": {"read_lineage": {}, "list_rows": [{"id": "root", "source": "cli"}]},
            "undetermined": {"read_lineage": {"parentThreadId": None}, "list_lineage": {"source": "unknown"}},
        }
        unknown = {"other-id-child", "other-id-root", "undetermined"}
        for policy in ("notify", "skip", "error"):
            with self.subTest(policy=policy), self.assertLogs("notify", "INFO") as logs:
                async with self.running_monitor(
                    notification={"thread_url_template": "codex://threads/{thread_id}"},
                    server_overrides={"on_lookup_failure": policy, "skip_archived": False, "skip_ephemeral": False},
                ) as client:
                    for thread_id in self.fixture.metadata:
                        await self.fixture.status(client, thread_id, "active", USER_INPUT)
                    await self.wait_for(lambda: len(self.monitor.waiting_flags) == len(self.fixture.metadata)
                                        and not self.monitor.action_checks)
                expected = {"listed-root"} | (unknown if policy == "notify" else set())
                delivered = [self.messages.get_nowait().split("codex://threads/")[-1]
                             for _ in range(self.messages.qsize())]
                self.assertCountEqual(delivered, expected)
                failures = [record for record in logs.records if record.getMessage().startswith(
                    f"App-server lookup incomplete for sub-agent thread (on_lookup_failure={policy}"
                )]
                level = logging.ERROR if policy == "error" else logging.WARNING
                self.assertCountEqual([(record.thread_id, record.levelno) for record in failures],
                                      [(thread_id, level) for thread_id in unknown])

    async def test_action_alerts_share_lookup_policy_and_delivery_settings(self):
        self.fixture.metadata = {
            "missing": {"read_failure": True, "list_missing": True},
            "temporary": {"archived": True, "ephemeral": True},
        }
        options = {
            "include_project": False, "title": "Codex Work", "thread_url_template": "codex://threads/{thread_id}",
        }
        for policy in ("notify", "skip", "error"):
            with self.subTest(policy=policy):
                level = "ERROR" if policy == "error" else "WARNING"
                with self.assertLogs("notify", level) as logs, patch("notifications.send_telegram") as telegram:
                    async with self.running_monitor(
                        notification=options,
                        server_overrides={"on_lookup_failure": policy, "skip_ephemeral": False, "skip_archived": False},
                        telegram={"enabled": True},
                    ) as client:
                        for thread_id in ("missing", "temporary"):
                            await self.fixture.status(client, thread_id, "active", USER_INPUT)
                        await self.wait_for(lambda: len(self.monitor.waiting_flags) == 2 and not self.monitor.action_checks)
                    links = ["temporary", "missing"] if policy == "notify" else ["temporary"]
                    expected = [
                        f"🔔 Codex Work - Action required\n\nWaiting for user input\n\n🔗 Thread: codex://threads/{name}"
                        for name in links
                    ]
                    self.assertCountEqual([telegram_call.args[1] for telegram_call in telegram.call_args_list], expected)
                    self.assertEqual(self.messages.qsize(), len(expected))
                    self.assertCountEqual([self.messages.get_nowait() for _ in expected], expected)
                self.assertIn(f"on_lookup_failure={policy}", "\n".join(logs.output))

    async def test_checks_delayed_history_and_ignores_older_and_unsuccessful_turns(self):
        previous = completion("old", completed_at=self.startup - 1)
        self.fixture.loaded_pages = [["thread"]]
        self.fixture.histories["thread"] = [[previous]]
        async with self.running_monitor() as client:
            await self.wait_for(lambda: self.fixture.requests["thread/turns/list"] >= 1)
            await self.fixture.status(client, "thread", "active")
            await self.fixture.status(client, "thread", "idle")
            await self.wait_for(lambda: self.fixture.requests["thread/turns/list"] >= 3)
            self.fixture.histories["thread"] = [[completion("new")], [previous]]
            await self.wait_for(lambda: self.fixture.requests["thread/turns/list"] >= 5)
            self.fixture.histories["thread"] = [
                [self.recent("failed", status="failed"), self.recent("interrupted", status="interrupted")],
                [self.recent("new"), previous],
            ]
            message = await asyncio.wait_for(self.messages.get(), 3)
            self.assertIn("📝 Request:\nrequest new", message)
            self.assertIn("📋 Result:\nresponse new", message)
            await self.wait_for(lambda: ("thread", "failed") in self.monitor.processed)
        self.assertEqual(self.send.call_count, 1)

    async def test_startup_recovers_delayed_history_without_a_status_event(self):
        self.startup = 10_000.5
        previous = completion("before-startup", completed_at=10_000)
        self.fixture.loaded_pages = [["thread"]]
        self.fixture.histories["thread"] = [[previous]]
        with patch("monitor.time") as clock:
            clock.time.return_value = 10_010
            async with self.running_monitor():
                await self.wait_for(lambda: self.fixture.requests["thread/turns/list"] >= 1)
                self.fixture.histories["thread"] = [[completion("startup", completed_at=10_001), previous]]
                self.assertIn("request startup", await asyncio.wait_for(self.messages.get(), 0.5))
        self.assertEqual(self.send.call_count, 1)

    async def test_regular_completion_uses_first_active_second_and_completion_time(self):
        now = 30_000
        self.startup = now - 7 * 3600
        with patch("monitor.time") as clock:
            clock.time.return_value = self.startup + 1
            async with self.running_monitor() as client:
                await self.wait_for(lambda: self.monitor.loading is None)
                clock.time.return_value = now - 3600 + 0.9
                for thread_id in ("idle", "notLoaded", "systemError"):
                    await self.fixture.status(client, thread_id, "active")
                await self.wait_for(lambda: len(self.monitor.active_since) == 3)
                clock.time.return_value = now + 31.9
                for thread_id in ("idle", "notLoaded", "systemError"):
                    self.fixture.histories[thread_id] = [[
                        completion(thread_id, started_at=now - 5 * 3600, completed_at=now),
                        completion("two-hours-old", completed_at=now - 2 * 3600),
                        completion("six-hours-old", completed_at=now - 6 * 3600),
                    ]]
                    await self.fixture.status(client, thread_id, "active")
                    await self.fixture.status(client, thread_id, thread_id)
                messages = [await asyncio.wait_for(self.messages.get(), 1) for _ in range(3)]
                self.assertCountEqual(
                    [message.split("request ")[1].splitlines()[0] for message in messages],
                    ["idle", "notLoaded", "systemError"],
                )
                await self.wait_for(lambda: not self.monitor.scans)
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(self.fixture.requests["thread/read"], 3)

    async def test_late_initial_connection_uses_cutoff_captured_before_loaded_snapshot(self):
        self.startup = 10_000.5
        connected_at = 10_100
        loaded = self.fixture.deferred["thread/loaded/list", None] = asyncio.Queue()
        self.fixture.loaded_pages = [["thread"]]
        self.fixture.histories["thread"] = [[
            completion("at-cutoff", completed_at=connected_at - 30),
            completion("before-cutoff", completed_at=connected_at - 31),
        ]]
        with patch("monitor.time") as clock:
            clock.time.return_value = connected_at + 0.9
            async with self.running_monitor() as client:
                snapshot = await asyncio.wait_for(loaded.get(), 1)
                clock.time.return_value += 60
                await client.send(snapshot)
                self.assertIn("request at-cutoff", await asyncio.wait_for(self.messages.get(), 1))
                await self.wait_for(lambda: not self.monitor.scans)
        self.assertEqual(self.send.call_count, 1)

    async def test_reconnect_recovers_previous_and_newly_loaded_threads_once(self):
        self.fixture.loaded_pages = [["gone"], ["still"]]
        first = self.recent("first")
        self.fixture.histories["still"] = [[first]]
        async with self.running_monitor() as client:
            self.assertIn("request first", await asyncio.wait_for(self.messages.get(), 3))
            await self.fixture.status(client, "gone", "active")
            await self.wait_for(lambda: "gone" in self.monitor.active_since)
            await client.close()
            await self.wait_for(lambda: self.monitor.disconnected_at is not None)
            self.fixture.loaded_pages = [["still"], ["new"]]
            self.fixture.histories["still"] = [[first], [first]]
            self.fixture.histories["gone"] = [[self.recent("missed-from-gone")]]
            self.fixture.histories["new"] = [[self.recent("missed-from-new")]]
            reconnected = await asyncio.wait_for(self.fixture.clients.get(), 3)
            for _ in range(2):
                await self.fixture.status(reconnected, "still", "idle")
                await self.fixture.status(reconnected, "new", "idle")
            results = [await asyncio.wait_for(self.messages.get(), 3) for _ in range(2)]
            await self.wait_for(lambda: self.fixture.requests["thread/loaded/list"] >= 4)
            self.assertCountEqual(
                [message.split("request ")[1].splitlines()[0] for message in results],
                ["missed-from-gone", "missed-from-new"],
            )
        self.assertEqual(self.send.call_count, 3)

    async def test_reconnect_recovers_later_visible_turn_after_delivering_an_earlier_one(self):
        self.fixture.loaded_pages = [[]]
        async with self.running_monitor() as client:
            await self.wait_for(lambda: self.fixture.requests["thread/loaded/list"] >= 1)
            await client.close()
            await self.wait_for(lambda: self.monitor.disconnected_at is not None)
            self.fixture.loaded_pages = [["thread"]]
            first = self.recent("already-visible")
            self.fixture.histories["thread"] = [[first]]
            await asyncio.wait_for(self.fixture.clients.get(), 3)
            self.assertIn("request already-visible", await asyncio.wait_for(self.messages.get(), 3))
            self.fixture.histories["thread"] = [[self.recent("visible-later"), first]]
            self.assertIn("request visible-later", await asyncio.wait_for(self.messages.get(), 0.5))
        self.assertEqual(self.send.call_count, 2)

    async def test_reconnect_rebases_running_and_pending_checks(self):
        self.startup = 10_000
        for outage in (2, 60):
            with self.subTest(outage=outage), patch("monitor.time") as clock:
                self.fixture = Fixture()
                clock.time.return_value = self.startup + 1
                async with self.running_monitor(server_overrides={"timeout_seconds": 2}) as client:
                    await self.wait_for(lambda: self.monitor.loading is None)
                    await self.fixture.status(client, "running", "active")
                    await self.fixture.status(client, "pending", "active")
                    await self.fixture.status(client, "pending", "idle")
                    await self.wait_for(lambda: "pending" in self.monitor.pending)
                    clock.time.return_value += 100
                    await client.close()
                    await self.wait_for(lambda: self.monitor.disconnected_at is not None)
                    disconnected_at = self.monitor.disconnected_at
                    clock.time.return_value = disconnected_at + outage + 0.9
                    cutoff = disconnected_at + max(0, outage - 30)
                    self.fixture.loaded_pages = [["running", "new"]]
                    loaded = self.fixture.deferred["thread/loaded/list", None] = asyncio.Queue()
                    for thread_id in ("running", "pending", "new"):
                        self.fixture.histories[thread_id] = [[
                            completion(thread_id, started_at=self.startup, completed_at=cutoff),
                            completion("too-old-" + thread_id, completed_at=cutoff - 1),
                        ]]
                    reconnected = await asyncio.wait_for(self.fixture.clients.get(), 3)
                    snapshot = await asyncio.wait_for(loaded.get(), 1)
                    # Live events can arrive before the recovery snapshot is available.
                    for thread_id in ("running", "pending"):
                        await self.fixture.status(reconnected, thread_id, "idle")
                    messages = [await asyncio.wait_for(self.messages.get(), 1) for _ in range(2)]
                    self.assertCountEqual(
                        [message.split("request ")[1].splitlines()[0] for message in messages],
                        ["running", "pending"],
                    )
                    await reconnected.send(snapshot)
                    self.assertIn("request new", await asyncio.wait_for(self.messages.get(), 1))
                    await self.wait_for(lambda: not self.monitor.scans)
                    await self.monitor.notifier.drain()
                    self.assertTrue(self.messages.empty())
        self.assertEqual(self.send.call_count, 6)

    async def test_idle_only_checks_keep_receipt_cutoff_through_queueing_and_history_delays(self):
        self.startup = 10_000.5
        received_at = 10_300
        with patch("monitor.time") as clock:
            clock.time.return_value = self.startup + 1
            async with self.running_monitor() as client:
                await self.wait_for(lambda: self.monitor.loading is None)
                self.monitor.slots = asyncio.Semaphore(0)
                clock.time.return_value = received_at + 0.9
                await self.fixture.status(client, "thread", "idle")
                await self.wait_for(lambda: "thread" in self.monitor.pending)
                clock.time.return_value += 60
                self.monitor.slots.release()
                await self.wait_for(lambda: self.fixture.requests["thread/turns/list"] >= 1)
                clock.time.return_value += 60
                first = completion("same-second-first", completed_at=received_at - 30)
                previous = completion("before-cutoff", completed_at=received_at - 31)
                self.fixture.histories["thread"] = [[first, previous]]
                self.assertIn("request same-second-first", await asyncio.wait_for(self.messages.get(), 1))
                second = completion("same-second-second", completed_at=received_at - 30)
                self.fixture.histories["thread"] = [[second, first, previous]]
                self.assertIn("request same-second-second", await asyncio.wait_for(self.messages.get(), 1))
                await self.wait_for(lambda: not self.monitor.scans)
        self.assertEqual(self.send.call_count, 2)

    async def test_overlapping_status_events_can_refer_to_two_completions_in_one_second(self):
        async with self.running_monitor():
            await self.wait_for(lambda: self.monitor.loading is None)
            completed_at = int(time.time())
            with patch("monitor.time") as clock:
                for active_at in (completed_at, completed_at + 1):
                    clock.time.return_value = active_at + 0.9
                    for state in ("active", "idle"):
                        self.monitor.on_status({"threadId": "thread", "status": {"type": state}})
            first = completion("same-second-first", completed_at=completed_at)
            self.fixture.histories["thread"] = [[first]]
            self.assertIn("request same-second-first", await asyncio.wait_for(self.messages.get(), 2))
            second = completion("same-second-second", completed_at=completed_at)
            self.fixture.histories["thread"] = [[second, first]]
            self.assertIn("request same-second-second", await asyncio.wait_for(self.messages.get(), 2))
        self.assertEqual(self.send.call_count, 2)

    async def test_available_completion_survives_a_failure_fetching_an_older_page(self):
        self.fixture.histories["thread"] = [
            [self.recent("available")], AppServerError("older page unavailable"),
        ]
        with self.assertLogs("notify", "WARNING") as logs, patch("monitor.HISTORY_TIMEOUT", 0.15):
            async with self.running_monitor() as client:
                await self.fixture.status(client, "thread", "idle")
                self.assertIn("request available", await asyncio.wait_for(self.messages.get(), 0.5))
                await self.wait_for(lambda: "thread" not in self.monitor.scans)
        self.assertEqual(self.send.call_count, 1)
        self.assertEqual([MonitorFormatter().format(record) for record in logs.records], [
            "Turn history unavailable (thread/turns/list failed (JSON-RPC error -32600)) thread_id='thread'",
        ])

    async def test_expired_history_checks_report_incomplete_completions_with_ids(self):
        no_summary = self.recent("no-summary")
        del no_summary["items"]
        self.fixture.loaded_pages = [["thread"]]
        self.fixture.histories["thread"] = [[
            no_summary, completion("no-timestamp"), completion("running", status="inProgress"),
        ]]
        with self.assertLogs("notify", "WARNING") as logs, patch("monitor.HISTORY_TIMEOUT", 0.15):
            async with self.running_monitor():
                await self.wait_for(lambda: self.monitor.loading is None and not self.monitor.scans)
        self.assertEqual(self.send.call_count, 0)
        self.assertCountEqual([MonitorFormatter().format(record) for record in logs.records], [
            "Turn history is incomplete (missing or invalid item summary) thread_id='thread' turn_id='no-summary'",
            "Turn history is incomplete (missing or invalid completion timestamp) "
            "thread_id='thread' turn_id='no-timestamp'",
        ])

    async def test_large_summary_does_not_disconnect_the_monitor(self):
        turn = self.recent("large")
        turn["items"][0]["content"][0]["text"] += "a" * (1024 * 1024)
        self.fixture.histories["thread"] = [[turn]]
        async with self.running_monitor() as client:
            await self.fixture.status(client, "thread", "idle")
            self.assertIn("request large", await asyncio.wait_for(self.messages.get(), 0.5))
            self.assertEqual(self.fixture.requests["initialize"], 1)

    async def test_busy_history_workers_do_not_expire_a_turn_before_its_first_lookup(self):
        occupied = set()
        release = asyncio.Event()
        process_turn = Monitor.process_turn

        async def block_other_turns(monitor, thread_id, turn):
            if thread_id == "queued":
                await process_turn(monitor, thread_id, turn)
            else:
                occupied.add(thread_id)
                await release.wait()

        with patch.object(Monitor, "process_turn", block_other_turns), patch("monitor.HISTORY_TIMEOUT", 0.3):
            async with self.running_monitor() as client:
                for index in range(8):
                    thread_id = f"busy-{index}"
                    self.fixture.histories[thread_id] = [[self.recent(thread_id)]]
                    await self.fixture.status(client, thread_id, "idle")
                await self.wait_for(lambda: len(occupied) == 8)
                self.fixture.histories["queued"] = [[self.recent("queued")]]
                await self.fixture.status(client, "queued", "idle")
                await self.wait_for(lambda: "queued" in self.monitor.pending)
                await asyncio.sleep(0.35)
                release.set()
                self.assertIn("request queued", await asyncio.wait_for(self.messages.get(), 2))

    async def test_filters_and_metadata_error_do_not_stop_other_turns(self):
        created_at = int(self.startup) - 2
        self.fixture.loaded_pages = [["unknown", "excluded", "archive", "ephemeral", "temp", "goal", "bad", "ok"]]
        self.fixture.metadata.update({
            "unknown": {"goal": goal_snapshot("unknown", "complete", created_at)},
            "excluded": {"cwd": "/projects/hidden"},
            "archive": {"archived": True},
            "ephemeral": {"ephemeral": True},
            "temp": {"history_unavailable": True},
            "goal": {"goal": goal_snapshot("goal", "active", created_at, int(time.time()))},
            "bad": {"goal_failure": "private goal"},
        })
        self.fixture.histories = {name: [[self.recent(f"turn-{name}")]] for name in self.fixture.loaded_pages[0]}
        self.fixture.histories["unknown"] = [[self.recent("turn-unknown", started_at=created_at + 1, duration=None)]]
        with self.assertLogs("notify", level="INFO") as logs:
            async with self.running_monitor(
                notification={"excluded_project_paths": ["/projects/hidden/"]},
                server_overrides={"on_lookup_failure": "error"},
            ) as client:
                await self.wait_for(lambda: len(self.monitor.processed) == 7)
                messages = [await asyncio.wait_for(self.messages.get(), 3) for _ in range(2)]
                self.assertCountEqual(
                    [message.split("request ")[1].splitlines()[0] for message in messages],
                    ["turn-ok", "turn-unknown"],
                )
                self.fixture.histories["later"] = [[self.recent("later")]]
                await self.fixture.status(client, "later", "idle")
                self.assertIn("request later", await asyncio.wait_for(self.messages.get(), 3))
        self.assertEqual(self.send.call_count, 3)
        diagnostics = [MonitorFormatter().format(record) for record in logs.records
                       if record.getMessage().startswith(("Skipped", "App-server lookup incomplete"))]
        self.assertCountEqual(diagnostics, [
            "Skipped notification from an excluded project thread_id='excluded' turn_id='turn-excluded'",
            "Skipped notification due to archived thread thread_id='archive' turn_id='turn-archive'",
            "Skipped notification due to ephemeral thread thread_id='ephemeral' turn_id='turn-ephemeral'",
            "Skipped turn history (thread history is unavailable for ephemeral threads) thread_id='temp'",
            "Skipped completion notification for a Goal turn thread_id='goal' turn_id='turn-goal'",
            "App-server lookup incomplete for Goal state (on_lookup_failure=error; "
            "thread/goal/get failed (JSON-RPC error -32600)) thread_id='bad' turn_id='turn-bad'",
        ])
        self.assertNotIn("private goal", "\n".join(logs.output))

    async def test_other_lookup_policies_and_disabled_filters(self):
        for policy, expected in (("notify", 1), ("skip", 0), ("error", 0)):
            with self.subTest(policy=policy):
                before = self.send.call_count
                self.fixture.loaded_pages = [["archived", "missing", "temporary"]]
                self.fixture.metadata = {
                    "archived": {"archived": True, "ephemeral": True},
                    "missing": {"read_failure": True, "list_missing": True, "goal_failure": "private goal"},
                    "temporary": {"history_unavailable": True},
                }
                self.fixture.histories = {name: [[self.recent(name)]] for name in self.fixture.loaded_pages[0]}
                async with self.running_monitor(
                    notification={"skip_active_goals": False},
                    server_overrides={
                        "skip_ephemeral": False, "skip_archived": False, "on_lookup_failure": policy,
                    },
                ):
                    await self.wait_for(
                        lambda: len(self.monitor.processed) == 2 and "temporary" not in self.monitor.pending
                    )
                    await self.monitor.notifier.drain()
                self.assertEqual(self.send.call_count - before, expected + 1)
        self.assertEqual(self.fixture.requests["thread/goal/get"], 6)

    async def test_slow_delivery_does_not_block_events_or_another_destination(self):
        release = threading.Event()
        started = asyncio.Event()
        self.fixture.histories["done"] = [[self.recent("completed-turn")]]
        self.fixture.histories["excluded"] = [[self.recent("excluded-turn")]]
        self.fixture.metadata["excluded"] = {"archived": True}

        def slow_telegram(_config, message, _timeout):
            if "Action required" not in message:
                raise RuntimeError("private delivery details")
            self.loop.call_soon_threadsafe(started.set)
            release.wait(3)

        with self.assertLogs("notify") as logs, patch("notifications.send_telegram", side_effect=slow_telegram):
            async with self.running_monitor(telegram={"enabled": True}) as client:
                try:
                    await self.fixture.status(client, "waiting", "active", USER_INPUT)
                    await asyncio.wait_for(started.wait(), 3)
                    self.assertIn("Action required", await asyncio.wait_for(self.messages.get(), 3))
                    await self.fixture.status(client, "done", "idle")
                    await self.fixture.status(client, "excluded", "active", APPROVAL)
                    await self.wait_for(lambda: "excluded" in self.monitor.waiting_flags
                                        and "excluded" not in self.monitor.action_checks)
                    await self.fixture.status(client, "excluded", "idle")
                    self.assertIn("request completed-turn", await asyncio.wait_for(self.messages.get(), 3))
                    await self.wait_for(lambda: ("excluded", "excluded-turn") in self.monitor.processed)
                    await self.wait_for(lambda: any("Telegram delivery failed" in entry for entry in logs.output))
                finally:
                    release.set()
        diagnostics = [MonitorFormatter().format(record) for record in logs.records
                       if record.getMessage() != "Monitoring shared app-server"]
        self.assertCountEqual(diagnostics, [
            "Slack notification sent thread_id='waiting' notification_type='action_required'",
            "Telegram notification sent thread_id='waiting' notification_type='action_required'",
            "Slack notification sent thread_id='done' turn_id='completed-turn' notification_type='completion'",
            "Telegram delivery failed (RuntimeError) thread_id='done' turn_id='completed-turn' "
            "notification_type='completion'",
            "Skipped notification due to archived thread thread_id='excluded'",
            "Skipped notification due to archived thread thread_id='excluded' turn_id='excluded-turn'",
        ])

    @unittest.skipUnless(hasattr(socket, "AF_UNIX"), "Unix sockets unavailable")
    async def test_unix_websocket_receives_completion(self):
        with tempfile.TemporaryDirectory() as directory:
            async with self.running_monitor(unix=Path(directory) / "app.sock") as client:
                self.fixture.histories["thread"] = [[self.recent("unix")]]
                await self.fixture.status(client, "thread", "idle")
                self.assertIn("request unix", await asyncio.wait_for(self.messages.get(), 3))


class IdleConnection:
    def __init__(self, fixture, notify):
        self.fixture = fixture
        self.notify = notify
        self.closed = asyncio.Event()
        self.failure = None

    async def request(self, method, params, *, timeout=None):
        result = self.fixture.answer(method, params)
        queue = self.fixture.deferred.get((method, params.get("threadId")))
        if queue is not None:
            response = asyncio.get_running_loop().create_future()
            queue.put_nowait((response, result))
            return await response
        return result

    async def wait_closed(self):
        await self.closed.wait()
        raise self.failure

    def disconnect(self):
        self.failure = ConnectionLost("test disconnect")
        self.closed.set()


class GoalIdleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = Fixture()
        self.connections = []
        self.now = 100
        self.wall = int(time.time())
        self.started_at = self.wall - 60
        loop = asyncio.get_running_loop()
        loop.set_debug(False)
        clock = patch.object(loop, "time", new=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        wall_clock = patch("monitor.time.time", new=lambda: self.wall)
        wall_clock.start()
        self.addCleanup(wall_clock.stop)

    @asynccontextmanager
    async def open(self, notify, timeout):
        rpc = IdleConnection(self.fixture, notify)
        self.connections.append(rpc)
        yield rpc

    async def start(self, **options):
        notifier = Notifier({"notification": options})
        self.messages = []
        notifier.send = lambda message, **context: self.messages.append((message, context))
        settings = Settings.from_config({"endpoint": "ws://127.0.0.1:8765"})
        self.monitor = Monitor(settings, self, notifier, self.started_at)
        task = asyncio.create_task(self.monitor.run())
        self.addAsyncCleanup(self.stop, task)
        await self.until(lambda: self.monitor.rpc is not None and self.monitor.loading is None)

    @staticmethod
    async def stop(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def until(self, condition):
        for _ in range(100):
            if condition():
                return
            await asyncio.sleep(0)
        self.fail("monitor did not reach the expected state")

    async def advance(self, seconds):
        self.now += seconds
        for _ in range(20):
            await asyncio.sleep(0)

    def notify(self, method, **params):
        self.connections[-1].notify(method, params)

    def status(self, thread_id, state):
        self.notify("thread/status/changed", threadId=thread_id, status={"type": state, "activeFlags": []})

    def goal(self, thread_id, status, *, created=None, turn_id=None):
        if status is None:
            self.fixture.metadata[thread_id]["goal"] = None
            self.notify("thread/goal/cleared", threadId=thread_id)
            return
        created = self.started_at + 1 if created is None else created
        snapshot = goal_snapshot(thread_id, status, created, self.wall)
        self.fixture.metadata.setdefault(thread_id, {})["goal"] = snapshot
        self.notify("thread/goal/updated", threadId=thread_id, turnId=turn_id, goal=snapshot)

    def history(self, thread_id, turn_id, status="completed"):
        turn = completion(turn_id, status=status, started_at=self.wall, completed_at=time.time())
        self.fixture.histories[thread_id] = [[turn, *self.fixture.histories.get(thread_id, [[]])[0]]]

    def waiting(self, thread_id):
        interval = self.monitor.idle_intervals.get(thread_id)
        return interval is not None and interval.task is not None

    def idle_messages(self):
        return [(context["thread_id"], context["turn_id"]) for _, context in self.messages
                if context["notification_type"] == "goal_idle"]

    async def test_deadline_and_duplicate_idle_observations(self):
        await self.start(thread_url_template="codex://threads/{thread_id}")
        self.goal("thread", "active")
        self.history("thread", "turn")
        self.status("thread", "idle")
        await self.until(lambda: self.waiting("thread"))
        self.wall += 300
        await self.advance(5)
        self.status("thread", "idle")
        await self.advance(24)
        self.assertEqual(self.idle_messages(), [])
        await self.advance(1)
        self.assertEqual(self.idle_messages(), [("thread", "turn")])
        message, _ = self.messages[0]
        self.assertIn("Codex CLI - Goal idle", message)
        self.assertIn("The turn has completed and the thread has been idle for 30 seconds.", message)
        self.assertIn("Project: example", message)
        self.assertIn("response turn", message)
        self.assertIn("codex://threads/thread", message)
        self.status("thread", "idle")
        await self.advance(30)
        self.assertEqual(self.idle_messages(), [("thread", "turn")])

    async def test_resume_restarts_wait_independently_of_other_threads(self):
        await self.start(include_project=False, include_output=False)
        for thread_id in ("one", "two"):
            self.goal(thread_id, "active")
            self.history(thread_id, "first")
            self.status(thread_id, "idle")
        await self.until(lambda: self.waiting("one") and self.waiting("two"))
        await self.advance(5)
        self.status("one", "active")
        await self.advance(3)
        self.status("one", "idle")
        await self.advance(1)
        self.assertFalse(self.waiting("one"))
        self.history("one", "second")
        await self.advance(1)
        await self.until(lambda: self.waiting("one"))
        await self.advance(20)
        self.assertEqual(self.idle_messages(), [("two", "first")])
        await self.advance(8)
        self.assertEqual(self.idle_messages(), [("two", "first"), ("one", "second")])
        self.assertNotIn("response second", self.messages[-1][0])
        self.assertNotIn("Project", self.messages[-1][0])

    async def test_delayed_history_preserves_original_deadline(self):
        await self.start()
        for thread_id in ("before", "after"):
            self.goal(thread_id, "active")
            self.status(thread_id, "idle")
        await self.advance(0)
        await self.advance(20)
        self.history("before", "turn")
        await self.advance(1)
        await self.until(lambda: self.waiting("before"))
        await self.advance(8)
        self.assertEqual(self.idle_messages(), [])
        await self.advance(1)
        self.assertEqual(self.idle_messages(), [("before", "turn")])
        await self.advance(5)
        self.history("after", "turn")
        await self.advance(1)
        self.assertEqual(self.idle_messages(), [("before", "turn"), ("after", "turn")])

    async def test_in_flight_history_cannot_confirm_a_new_idle_interval(self):
        await self.start()
        self.goal("thread", "active")
        requests = self.fixture.deferred["thread/turns/list", "thread"] = asyncio.Queue()
        self.history("thread", "old")
        self.status("thread", "idle")
        await self.until(lambda: not requests.empty())
        old_reply, old_history = requests.get_nowait()
        await self.advance(5)
        self.status("thread", "active")
        self.notify("turn/started", threadId="thread", turn={"id": "new"})
        self.status("thread", "idle")
        old_reply.set_result(old_history)
        await self.until(lambda: not requests.empty())
        stale_reply, stale_history = requests.get_nowait()
        stale_reply.set_result(stale_history)
        await self.advance(0)
        await self.advance(30)
        self.assertEqual(self.idle_messages(), [])
        self.assertFalse(self.waiting("thread"))
        self.history("thread", "new")
        await self.until(lambda: not requests.empty())
        reply, _ = requests.get_nowait()
        del self.fixture.deferred["thread/turns/list", "thread"]
        reply.set_result(self.fixture.page(self.fixture.histories["thread"], 0))
        await self.until(lambda: bool(self.idle_messages()))
        self.assertEqual(self.idle_messages(), [("thread", "new")])

    async def test_unidentified_prior_turn_is_not_used_after_resuming_in_same_second(self):
        await self.start()
        self.goal("thread", "active")
        requests = self.fixture.deferred["thread/turns/list", "thread"] = asyncio.Queue()
        self.history("thread", "old")
        self.status("thread", "idle")
        await self.until(lambda: not requests.empty())
        reply, history = requests.get_nowait()
        await self.advance(5)
        self.status("thread", "active")
        self.status("thread", "idle")
        del self.fixture.deferred["thread/turns/list", "thread"]
        reply.set_result(history)
        await self.advance(0)
        await self.advance(30)
        self.assertEqual(self.idle_messages(), [])
        self.wall += 1
        self.history("thread", "new")
        await self.advance(1)
        self.assertEqual(self.idle_messages(), [("thread", "new")])

    async def test_a_turn_linked_to_the_previous_goal_cannot_alert_for_its_replacement(self):
        await self.start()
        self.goal("thread", "active", turn_id="old")
        self.history("thread", "old")
        self.goal("thread", "active", created=self.wall)
        self.status("thread", "idle")
        await self.until(lambda: ("thread", "old") in self.monitor.processed)
        await self.advance(30)
        self.assertEqual(self.messages, [])

    async def test_goal_changes_cancel_pending_alerts_and_keep_stop_notifications(self):
        await self.start(include_output=False)
        states = ("complete", "blocked", "paused", "deleted", "replaced")
        for state in states:
            self.goal(state, "active")
            self.history(state, "turn")
            self.status(state, "idle")
        await self.until(lambda: all(self.waiting(state) for state in states))
        await self.advance(5)
        for state in states:
            if state == "deleted":
                self.goal(state, None)
            elif state == "replaced":
                self.goal(state, "active", created=self.started_at + 2)
            else:
                self.goal(state, state, turn_id="turn")
            self.status(state, "idle")
        await self.until(lambda: len(self.messages) == 2)
        await self.advance(30)
        self.assertEqual(self.idle_messages(), [])
        self.assertCountEqual(
            [context["notification_type"] for _, context in self.messages],
            ["goal_completed", "goal_interrupted"],
        )

    async def test_non_idle_status_and_failed_turns_cancel_or_prevent_alerts(self):
        await self.start()
        for state in ("systemError", "notLoaded"):
            self.goal(state, "active")
            self.history(state, "turn")
            self.status(state, "idle")
        await self.until(lambda: self.waiting("systemError") and self.waiting("notLoaded"))
        for state in ("systemError", "notLoaded"):
            self.status(state, state)
        for state in ("failed", "interrupted"):
            self.goal(state, "active")
            self.history(state, "success-before-failure")
            self.history(state, "failure", state)
            self.status(state, "idle")
        await self.until(lambda: all((state, "failure") in self.monitor.processed
                                     for state in ("failed", "interrupted")))
        await self.advance(30)
        self.assertEqual(self.messages, [])

    async def test_disconnect_requires_new_idle_and_retains_deduplication(self):
        await self.start()
        self.goal("thread", "active")
        self.fixture.loaded_pages = [["thread"]]
        self.history("thread", "turn")
        self.status("thread", "idle")
        await self.until(lambda: self.waiting("thread"))
        await self.advance(5)
        for connection_count in (2, 3):
            self.connections[-1].disconnect()
            await self.until(lambda: self.monitor.rpc is None)
            await self.advance(0)
            await self.advance(1)
            await self.until(lambda: len(self.connections) == connection_count and self.monitor.loading is None)
            await self.advance(35)
            expected = [] if connection_count == 2 else [("thread", "turn")]
            self.assertEqual(self.idle_messages(), expected)
            self.status("thread", "idle")
            await self.advance(0)
            await self.advance(29)
            self.assertEqual(self.idle_messages(), expected)
            await self.advance(1)
            self.assertEqual(self.idle_messages(), [("thread", "turn")])

    async def test_first_idle_after_reconnect_uses_the_current_goal_and_recent_turn(self):
        await self.start()
        self.fixture.loaded_pages = [["same-goal", "new-goal"]]
        for thread_id in ("same-goal", "new-goal"):
            self.goal(thread_id, "active")
            self.status(thread_id, "active")
            self.history(thread_id, "turn")
        self.connections[-1].disconnect()
        self.wall += 5
        self.fixture.metadata["new-goal"]["goal"] = goal_snapshot(
            "new-goal", "active", self.wall - 1,
        )
        self.history("new-goal", "replacement-turn")
        requests = self.fixture.deferred["thread/goal/get", "new-goal"] = asyncio.Queue()
        await self.until(lambda: self.monitor.rpc is None)
        await self.advance(0)
        await self.advance(1)
        await self.until(lambda: len(self.connections) == 2)
        for thread_id in ("same-goal", "new-goal"):
            self.status(thread_id, "idle")
        await self.until(lambda: not requests.empty())
        reply, snapshot = requests.get_nowait()
        del self.fixture.deferred["thread/goal/get", "new-goal"]
        reply.set_result(snapshot)
        await self.advance(0)
        await self.advance(29)
        self.assertEqual(self.idle_messages(), [])
        await self.advance(1)
        self.assertCountEqual(self.idle_messages(), [
            ("same-goal", "turn"), ("new-goal", "replacement-turn"),
        ])

    async def test_deadline_rechecks_history_if_the_first_read_showed_an_older_turn(self):
        await self.start()
        cases = {
            "completed-after-completed": ("completed", "completed"),
            "completed-after-failed": ("failed", "completed"),
            "failed-after-completed": ("completed", "failed"),
        }
        for thread_id, (prior, _) in cases.items():
            self.goal(thread_id, "active")
            self.history(thread_id, "prior", prior)
            self.status(thread_id, "idle")
        await self.until(lambda: all(self.waiting(thread_id) for thread_id in cases))
        await self.advance(5)
        for thread_id, (_, latest) in cases.items():
            self.history(thread_id, "latest", latest)
        await self.advance(25)
        self.assertCountEqual(self.idle_messages(), [
            ("completed-after-completed", "latest"),
            ("completed-after-failed", "latest"),
        ])

    async def test_first_active_event_cannot_attribute_a_same_second_history_row(self):
        await self.start()
        self.goal("thread", "active")
        self.history("thread", "prior")
        self.status("thread", "active")
        self.status("thread", "idle")
        await self.advance(0)
        await self.advance(30)
        self.assertEqual(self.idle_messages(), [])
        self.wall += 1
        self.history("thread", "latest")
        await self.advance(1)
        self.assertEqual(self.idle_messages(), [("thread", "latest")])

    async def test_live_turn_identity_confirms_a_same_second_completion(self):
        await self.start()
        self.goal("thread", "active")
        self.status("thread", "active")
        self.notify("turn/started", threadId="thread", turn={"id": "latest"})
        self.history("thread", "latest")
        self.status("thread", "idle")
        await self.until(lambda: self.waiting("thread"))
        await self.advance(30)
        self.assertEqual(self.idle_messages(), [("thread", "latest")])

    async def test_deadline_revalidates_the_goal_before_the_live_stop_arrives(self):
        await self.start(include_output=False)
        self.goal("thread", "active")
        self.history("thread", "turn")
        self.status("thread", "idle")
        await self.until(lambda: self.waiting("thread"))
        self.fixture.metadata["thread"]["goal"] = goal_snapshot(
            "thread", "complete", self.started_at + 1, self.wall,
        )
        await self.advance(30)
        self.assertEqual(self.messages, [])
        self.goal("thread", "complete", turn_id="turn")
        await self.until(lambda: len(self.messages) == 1)
        self.assertEqual(self.messages[0][1]["notification_type"], "goal_completed")

    async def test_deadline_checks_thread_status_before_the_live_resume_arrives(self):
        await self.start()
        self.goal("thread", "active")
        self.history("thread", "turn")
        self.status("thread", "idle")
        await self.until(lambda: self.waiting("thread"))
        self.fixture.metadata["thread"]["status"] = {"type": "active"}
        await self.advance(30)
        self.assertEqual(self.messages, [])
        self.status("thread", "active")
        self.fixture.metadata["thread"]["status"] = {"type": "idle"}
        self.history("thread", "next")
        self.status("thread", "idle")
        await self.until(lambda: self.waiting("thread"))
        await self.advance(30)
        self.assertEqual(self.idle_messages(), [("thread", "next")])

    async def test_goal_snapshot_from_the_old_check_does_not_cancel_the_new_interval(self):
        await self.start()
        self.goal("thread", "active")
        self.history("thread", "old")
        self.wall += 1
        replacement = goal_snapshot("thread", "active", self.wall)
        self.fixture.metadata["thread"]["goal"] = replacement
        requests = self.fixture.deferred["thread/goal/get", "thread"] = asyncio.Queue()
        self.status("thread", "idle")
        await self.until(lambda: not requests.empty())
        reply, snapshot = requests.get_nowait()
        self.status("thread", "active")
        self.wall += 1
        self.history("thread", "new")
        self.status("thread", "idle")
        del self.fixture.deferred["thread/goal/get", "thread"]
        reply.set_result(snapshot)
        await self.until(lambda: self.waiting("thread"))
        await self.advance(30)
        self.assertEqual(self.idle_messages(), [("thread", "new")])

    async def test_exclusions_are_applied_at_delivery(self):
        await self.start(excluded_project_paths=["/projects/excluded"])
        exclusions = {
            "project": {"cwd": "/projects/excluded"},
            "ephemeral": {"ephemeral": True},
            "archived": {"archived": True},
        }
        for thread_id in exclusions:
            self.goal(thread_id, "active")
            self.history(thread_id, "turn")
            self.status(thread_id, "idle")
        await self.until(lambda: all(self.waiting(thread_id) for thread_id in exclusions))
        for thread_id, metadata in exclusions.items():
            self.fixture.metadata[thread_id].update(metadata)
        await self.advance(30)
        self.assertEqual(self.messages, [])

    async def test_zero_disables_goal_idle(self):
        await self.start(goal_idle_seconds=0)
        self.goal("thread", "active")
        self.history("thread", "turn")
        self.status("thread", "idle")
        await self.advance(60)
        self.assertEqual(self.messages, [])
        self.assertFalse(self.monitor.idle_intervals)

    async def test_fractional_wait_and_resume_during_delivery_lookup(self):
        await self.start(goal_idle_seconds=0.5)
        self.goal("thread", "active")
        self.history("thread", "turn")
        self.status("thread", "idle")
        await self.until(lambda: self.waiting("thread"))
        requests = self.fixture.deferred["thread/read", "thread"] = asyncio.Queue()
        await self.advance(0.25)
        self.assertTrue(requests.empty())
        await self.advance(0.25)
        reply, metadata = requests.get_nowait()
        reply.set_result(metadata)
        self.status("thread", "active")
        await self.advance(1)
        self.assertEqual(self.messages, [])


class BackoffTests(unittest.IsolatedAsyncioTestCase):
    async def test_reconnect_failures_grow_backoff_to_thirty_seconds(self):
        @asynccontextmanager
        async def refused(*args):
            raise OSError("offline")
            yield

        class Stopped(Exception):
            pass

        transport = type("OfflineTransport", (), {"open": staticmethod(refused)})()
        notifier = Notifier({})
        monitor = Monitor(Settings("ws://127.0.0.1:8765"), transport, notifier, 0)
        sleep = AsyncMock(side_effect=[None] * 6 + [Stopped()])
        with patch("monitor.asyncio.sleep", sleep), self.assertLogs("notify", "WARNING"):
            with self.assertRaises(Stopped):
                await monitor.run()
        self.assertEqual([call.args[0] for call in sleep.await_args_list], [1, 2, 4, 8, 16, 30, 30])
