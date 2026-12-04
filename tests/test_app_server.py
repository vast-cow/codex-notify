import asyncio
import json
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from app_server import AppServerError, Goal, RpcError, Settings, SOURCE_KINDS, lookup_goal, lookup_thread


ENDPOINT = "ws://127.0.0.1:8765"


class SettingsTests(unittest.TestCase):
    def test_defaults_match_example_and_enabled_is_ignored(self):
        config = json.loads(Path("config.example.json").read_text())
        defaults = Settings.from_config({"endpoint": ENDPOINT})
        self.assertEqual(Settings.from_config(config["app_server"]), defaults)
        self.assertEqual(Settings.from_config({"endpoint": ENDPOINT, "enabled": False}), defaults)
        self.assertEqual(Settings.from_config({"endpoint": ENDPOINT, "enabled": "legacy"}), defaults)

    def test_valid_endpoints(self):
        for endpoint in (ENDPOINT, "ws://[::1]:8765/", "unix:///tmp/codex socket.sock"):
            with self.subTest(endpoint=endpoint):
                self.assertEqual(Settings.from_config({"endpoint": endpoint}).endpoint, endpoint)

    def test_invalid_settings(self):
        for section in (
            None, {}, {"endpoint": "unix://relative"}, {"endpoint": "unix:///"},
            {"endpoint": "ws://host"}, {"endpoint": "ws://host:0"},
            {"endpoint": "ws://host:8765?a=b"}, {"endpoint": "ws://user:secret@host:8765"},
            {"endpoint": "wss://host:8765"}, {"endpoint": "ws://host:8765/untrusted"},
            {"endpoint": ENDPOINT, "skip_ephemeral": 0},
            {"endpoint": ENDPOINT, "skip_archived": "false"},
            {"endpoint": ENDPOINT, "timeout_seconds": float("nan")},
            {"endpoint": ENDPOINT, "timeout_seconds": 0},
            {"endpoint": ENDPOINT, "timeout_seconds": True},
            {"endpoint": ENDPOINT, "on_lookup_failure": "fail"},
        ):
            with self.subTest(section=section), self.assertRaises(ValueError) as error:
                Settings.from_config(section)
            self.assertNotIn("secret", str(error.exception))


class MetadataTests(unittest.IsolatedAsyncioTestCase):
    async def test_archive_membership_uses_exact_match_and_all_source_kinds(self):
        row = {"id": "thread", "cwd": "/project"}
        rpc = AsyncMock()
        rpc.request.side_effect = [
            {"thread": dict(row, ephemeral=False)}, {"data": [{"id": "different"}]},
            {"data": [row]},
        ]
        metadata = await lookup_thread(rpc, Settings(ENDPOINT), "thread")
        self.assertEqual((metadata.cwd, metadata.ephemeral, metadata.archived), ("/project", False, False))
        archive = rpc.request.call_args_list[1].args
        self.assertEqual(archive, ("thread/list", {
            "archived": True, "includedThreadIds": ["thread"], "sourceKinds": list(SOURCE_KINDS),
            "modelProviders": [], "limit": 1,
        }))

    async def test_ephemeral_short_circuits_archive_lookup(self):
        rpc = AsyncMock()
        rpc.request.return_value = {"thread": {"id": "thread", "cwd": "/project", "ephemeral": True}}
        metadata = await lookup_thread(rpc, Settings(ENDPOINT), "thread")
        self.assertIs(metadata.ephemeral, True)
        rpc.request.assert_awaited_once_with("thread/read", {"threadId": "thread", "includeTurns": False})

    async def test_unknown_ephemeral_does_not_prevent_confirmed_archive(self):
        rpc = AsyncMock()
        rpc.request.side_effect = [
            RpcError("thread/read", -32601, "unavailable"),
            {"data": [{"id": "thread", "cwd": "/project"}]},
        ]
        metadata = await lookup_thread(rpc, Settings(ENDPOINT), "thread")
        self.assertIsNone(metadata.ephemeral)
        self.assertIs(metadata.archived, True)
        self.assertEqual(rpc.request.await_count, 2)

    async def test_disabling_metadata_filters_still_looks_up_cwd(self):
        rpc = AsyncMock()
        rpc.request.return_value = {"thread": {"id": "thread", "cwd": "/project", "source": "cli"}}
        metadata = await lookup_thread(rpc, Settings(ENDPOINT, False, False), "thread")
        self.assertEqual(metadata.cwd, "/project")
        rpc.request.assert_awaited_once()

    async def test_sub_agent_markers_short_circuit_other_metadata_lookups(self):
        markers = (
            {"parentThreadId": "parent", "source": "cli"},
            {"parentThreadId": 42, "source": {"subAgent": None}},
            *({"parentThreadId": None, "source": {"subAgent": value}}
              for value in (None, False, "", {}, "review")),
        )
        for lineage in markers:
            with self.subTest(lineage=lineage):
                rpc = AsyncMock()
                rpc.request.return_value = {"thread": {"id": "thread", "cwd": False, **lineage}}
                metadata = await lookup_thread(rpc, Settings(ENDPOINT), "thread")
                self.assertIs(metadata.sub_agent, True)
                self.assertIsNone(metadata.cwd)
                rpc.request.assert_awaited_once_with("thread/read", {"threadId": "thread", "includeTurns": False})

    async def test_ordinary_thread_evidence_avoids_unnecessary_list_lookup(self):
        cases = ({"parentThreadId": None, "source": "cli"}, {"source": "appServer"},
                 {"source": {"custom": "integration"}})
        for lineage in cases:
            with self.subTest(lineage=lineage):
                rpc = AsyncMock()
                rpc.request.return_value = {"thread": {"id": "thread", "cwd": "/project", **lineage}}
                metadata = await lookup_thread(rpc, Settings(ENDPOINT, False, False), "thread")
                self.assertIs(metadata.sub_agent, False)
                rpc.request.assert_awaited_once()

    async def test_null_parent_without_ordinary_source_uses_matching_list_marker(self):
        rpc = AsyncMock()
        rpc.request.side_effect = [
            {"thread": {"id": "thread", "cwd": "/project", "parentThreadId": None}},
            {"data": [{"id": "thread", "source": {"subAgent": None}}]},
        ]
        metadata = await lookup_thread(rpc, Settings(ENDPOINT, False, False), "thread")
        self.assertIs(metadata.sub_agent, True)
        self.assertEqual(metadata.cwd, "/project")
        self.assertEqual(rpc.request.await_count, 2)

    async def test_incomplete_lineage_is_unknown_without_list_evidence(self):
        cases = (
            {"parentThreadId": None}, {"parentThreadId": None, "source": None},
            {"parentThreadId": None, "source": "unknown"}, {"parentThreadId": None, "source": {}},
            {"parentThreadId": 42, "source": "cli"},
        )
        for lineage in cases:
            with self.subTest(lineage=lineage):
                rpc = AsyncMock()
                rpc.request.side_effect = [
                    {"thread": {"id": "thread", "cwd": "/project", **lineage}},
                    {"data": []},
                    {"data": [{"id": "thread", "parentThreadId": None}]},
                ]
                metadata = await lookup_thread(rpc, Settings(ENDPOINT, False, False), "thread")
                self.assertIsNone(metadata.sub_agent)
                self.assertEqual(rpc.request.await_count, 3)

    async def test_fork_origin_and_unknown_or_malformed_markers_do_not_classify_thread(self):
        rpc = AsyncMock()
        rpc.request.side_effect = [
            {"thread": {"id": "thread", "cwd": "/project", "forkedFromId": "origin", "source": "unknown"}},
            {"data": []},
            {"data": [{"id": "thread", "parentThreadId": "", "source": {"custom": None}}]},
        ]
        metadata = await lookup_thread(rpc, Settings(ENDPOINT, False, False), "thread")
        self.assertIsNone(metadata.sub_agent)
        self.assertEqual(rpc.request.await_count, 3)

    async def test_mismatched_read_uses_classification_from_the_requested_list_row(self):
        rpc = AsyncMock()
        rpc.request.side_effect = [
            {"thread": {"id": "different", "cwd": "/other", "source": "cli"}},
            {"data": [{"id": "thread", "source": {"subAgent": None}}]},
        ]
        metadata = await lookup_thread(rpc, Settings(ENDPOINT, False, False), "thread")
        self.assertIs(metadata.sub_agent, True)
        self.assertIsNone(metadata.cwd)
        self.assertEqual(metadata.failures, ["thread identity mismatch"])
        self.assertEqual(rpc.request.await_count, 2)

    async def test_working_directory_mismatch_invalidates_metadata(self):
        rpc = AsyncMock()
        rpc.request.side_effect = [
            {"thread": {"id": "thread", "cwd": "/project", "ephemeral": False}},
            {"data": [{"id": "thread", "cwd": "/different"}]},
        ]
        metadata = await lookup_thread(rpc, Settings(ENDPOINT), "thread")
        self.assertIsNone(metadata.cwd)
        self.assertIsNone(metadata.ephemeral)
        self.assertIn("working directory", metadata.failures[0])

    async def test_list_sub_agent_marker_requires_consistent_working_directory(self):
        rpc = AsyncMock()
        rpc.request.side_effect = [
            {"thread": {"id": "thread", "cwd": "/project", "ephemeral": False, "parentThreadId": None}},
            {"data": [{"id": "thread", "cwd": "/different", "parentThreadId": "parent"}]},
        ]
        metadata = await lookup_thread(rpc, Settings(ENDPOINT), "thread")
        self.assertIsNone(metadata.sub_agent)
        self.assertIsNone(metadata.cwd)
        self.assertIsNone(metadata.ephemeral)
        self.assertIsNone(metadata.archived)
        self.assertEqual(metadata.failures, ["thread identity mismatch (working directory)"])

    async def test_list_row_can_upgrade_ordinary_read_classification(self):
        for lineage, expected in (({"source": {"subAgent": None}}, True), ({"parentThreadId": None}, False)):
            with self.subTest(lineage=lineage):
                rpc = AsyncMock()
                rpc.request.side_effect = [
                    {"thread": {"id": "thread", "cwd": "/project", "source": "cli"}},
                    {"data": [{"id": "thread", "cwd": "/project", **lineage}]},
                ]
                metadata = await lookup_thread(rpc, Settings(ENDPOINT), "thread")
                self.assertIs(metadata.sub_agent, expected)
                self.assertIs(metadata.archived, True)
                self.assertEqual(rpc.request.await_count, 2)

    async def test_goal_states_require_matching_thread(self):
        rpc = AsyncMock()
        fields = {"threadId": "thread", "objective": "Finish", "createdAt": 1, "updatedAt": 2}
        for status in ("active", "complete", "blocked", "paused", "usageLimited", "budgetLimited"):
            with self.subTest(status=status):
                rpc.request.return_value = {"goal": dict(fields, status=status)}
                self.assertEqual(await lookup_goal(rpc, "thread"), Goal(status, "Finish", 1, 2))
        for invalid in ({"threadId": "other"}, {"status": "unknown"}, {"createdAt": None}):
            with self.subTest(invalid=invalid), self.assertRaises(AppServerError):
                rpc.request.return_value = {"goal": {**fields, "status": "active", **invalid}}
                await lookup_goal(rpc, "thread")
        rpc.request.return_value = {"goal": None}
        self.assertIsNone(await lookup_goal(rpc, "thread"))
        rpc.request.assert_awaited_with("thread/goal/get", {"threadId": "thread"})

    async def test_metadata_timeout_leaves_archive_state_unknown(self):
        rpc = AsyncMock()
        rpc.request.side_effect = [
            {"thread": {"id": "thread", "cwd": "/project", "ephemeral": False}},
            asyncio.TimeoutError,
            {"data": [{"id": "different"}]},
        ]
        metadata = await lookup_thread(rpc, Settings(ENDPOINT), "thread")
        self.assertIsNone(metadata.archived)
        self.assertEqual(metadata.failures, ["thread/list timed out"])
