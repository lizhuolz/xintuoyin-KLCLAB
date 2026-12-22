"""Offline regressions binding project9 grants to the authenticated user."""
import asyncio
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from langchain_core.messages import AIMessage

from agent.tools.db_operator import sql_tool
from test_project9 import MemoryDB
from test_sql_flow_integration import app_functions
from utils.project_query import ProjectDB


PLAN = "SELECT PROJECT_NAME AS `项目名称` FROM t_project"
USER = {"tenant_id": 1, "staff_id": 51, "role": "user", "user_id": 81}


class Project9IdentityTests(unittest.TestCase):
    def setUp(self):
        self.fixture = MemoryDB()
        self.addCleanup(self.fixture.conn.close)
        self.fixture.grant(42)
        for context in (
            patch.dict(os.environ, XTY_SQL_PERMISSION_MODE="project9"),
            patch.object(ProjectDB, "_initialize", lambda db, *a: self.fixture.initialize(db)),
            patch.object(ProjectDB, "select_table", return_value=["t_project"]), patch.object(ProjectDB, "generate_sql", return_value=PLAN),
        ):
            context.start()
            self.addCleanup(context.stop)

    def invoke(self, user=None):
        return json.loads(sql_tool.invoke(
            {"question": "列出我有权查看的项目名称"},
            config={"configurable": {"sql_user": dict(USER) if user is None else user}},
        ))

    def assert_denied(self, result):
        self.assertIs(result["project9"], True, result)
        self.assertEqual(result["status"], "denied", result)
        self.assertIs(result["Access_check"], False, result)
        self.assertNotIn("data", result)

    def reassign_staff(self):
        self.fixture.run("UPDATE t_staff SET BELONG_USER_ID=82 WHERE ID=51")
        self.fixture.run("UPDATE tb_user_enterprise_role_tenant SET USER_ID=82 WHERE USER_ID=81")

    def test_current_user_can_query_its_staff_projects(self):
        result = self.invoke()
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["data"], [{"项目名称": "示例项目"}])

    def test_staff_reassignment_rejects_previous_authenticated_user(self):
        self.reassign_staff()
        self.assert_denied(self.invoke())
        result = self.invoke(dict(USER, user_id=82))
        self.assertEqual(result["status"], "ok", result)
        self.assertEqual(result["data"], [{"项目名称": "示例项目"}])

    def test_staff_reassignment_during_inference_rechecks_authenticated_user(self):
        def reassign_after_initial_grant(*args, **kwargs):
            self.reassign_staff()
            return PLAN

        with patch.object(ProjectDB, "generate_sql", side_effect=reassign_after_initial_grant):
            self.assert_denied(self.invoke())

    def test_other_authenticated_user_cannot_use_staff_identity(self):
        self.assert_denied(self.invoke(dict(USER, user_id=82)))

    def test_missing_authenticated_user_id_is_denied(self):
        user = dict(USER)
        del user["user_id"]
        self.assert_denied(self.invoke(user))

    def test_invalid_authenticated_user_id_is_denied(self):
        for user_id in (None, True, 0, -1, "invalid"):
            with self.subTest(user_id=user_id):
                self.assert_denied(self.invoke(dict(USER, user_id=user_id)))


class SQLIdentitySnapshotTests(unittest.TestCase):
    def snapshot(self, user):
        class Graph:
            async def astream(self, inputs, config, stream_mode):
                self.config = config
                yield AIMessage(content="离线测试回答"), {"langgraph_node": "sql_answer"}

        graph = Graph()
        namespace = app_functions(
            "_compact_preview", "_format_tool_result_preview", "_tool_trace_event",
            "_tool_trace_thinking_delta", "_strip_think_blocks", "iterate_chat_events",
            agent_app=graph,
        )

        async def collect():
            return [event async for event in namespace["iterate_chat_events"](
                "列出项目名称", "offline-identity", False, "ignored",
                raw_user_message="列出项目名称")]

        with patch.dict("sys.modules", {
            "services.user_auth": SimpleNamespace(get_current_user=lambda: user),
        }):
            asyncio.run(collect())
        return graph.config["configurable"]["sql_user"]

    def test_authenticated_user_id_is_in_server_sql_snapshot(self):
        self.assertEqual(self.snapshot(dict(USER)), USER)

    def test_snapshot_without_user_id_keeps_legacy_shape(self):
        user = {key: value for key, value in USER.items() if key != "user_id"}
        self.assertEqual(self.snapshot(user), user)


if __name__ == "__main__":
    unittest.main()
