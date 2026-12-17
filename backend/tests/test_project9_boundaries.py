"""Offline numeric and calendar-day boundaries for the project9 compiler."""
import os
import unittest
from unittest.mock import patch

from test_project9 import MemoryDB, invoke_tool
from utils.project_query import ProjectDB


class ProjectQueryBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = MemoryDB()
        self.addCleanup(self.fixture.conn.close)
        # MySQL compares DECIMAL columns numerically with bound strings. The
        # original fixture has no declared types, so add SQLite numeric affinity
        # before asserting numeric comparison results through the real compiler.
        self._numeric_columns("t_project", {"GENERAL_BUDGET"})
        self._numeric_columns("t_project_budget", {"PERSONNEL_LABOR_COSTS"})
        self._numeric_columns("t_project_user_r_d_time", {"R_D_HOUR"})
        self.fixture.grant(42, 179, 240)
        for context in (
            patch.dict(os.environ, XTY_SQL_PERMISSION_MODE="project9"),
            patch.object(ProjectDB, "_initialize", lambda db, *a: self.fixture.initialize(db)),
        ):
            context.start()
            self.addCleanup(context.stop)

    def _numeric_columns(self, table, numeric):
        names = [row[1] for row in self.fixture.run(f'PRAGMA table_info("{table}")')]
        definitions = ", ".join(
            f'"{name}" NUMERIC' if name in numeric else f'"{name}"' for name in names
        )
        self.fixture.run(f'ALTER TABLE "{table}" RENAME TO "{table}_untyped"')
        self.fixture.run(f'CREATE TABLE "{table}" ({definitions})')
        self.fixture.run(f'INSERT INTO "{table}" SELECT * FROM "{table}_untyped"')
        self.fixture.run(f'DROP TABLE "{table}_untyped"')

    def _ask(self, view, fields, where, **options):
        plan = dict(view=view, fields=fields, where=where, **options)
        with patch("utils.project_query._plan", return_value=plan):
            return invoke_tool("边界测试")

    def _assert_denied(self, result):
        self.assertEqual(result["status"], "denied", result)
        self.assertFalse(result["Access_check"])
        self.assertNotIn("data", result)

    def test_finite_json_decimal_budget_filters(self):
        self.fixture.run("UPDATE t_project SET GENERAL_BUDGET=800.25 WHERE ID=10")
        self.fixture.run("UPDATE t_project_budget SET PERSONNEL_LABOR_COSTS=10.25")
        for view, key, threshold, expected in (
            ("项目列表", "项目总预算", 800.125, 800.25),
            ("月度预算", "人员人工费", 10.125, 10.25),
        ):
            with self.subTest(view=view):
                result = self._ask(view, [key], [[key, ">", threshold]])
                self.assertEqual(result["status"], "ok", result)
                self.assertEqual(result["data"], [{key: expected}])

    def test_finite_json_decimal_hour_filters(self):
        self.fixture.run("UPDATE t_project_user_r_d_time SET R_D_HOUR=6.25 WHERE STAFF_ID=51")
        for operator, threshold in (("=", 6.25), (">", 6.125), ("<", 6.375), (">", -0.125)):
            with self.subTest(operator=operator, threshold=threshold):
                result = self._ask("人员工时表", ["研发工时"], [["研发工时", operator, threshold]])
                self.assertEqual(result["status"], "ok", result)
                self.assertEqual(result["data"], [{"研发工时": 6.25}])

    def test_nonfinite_and_boolean_filter_values_still_denied(self):
        for view, key in (("项目列表", "项目总预算"), ("月度预算", "人员人工费"), ("人员工时表", "研发工时")):
            for value in (float("nan"), float("inf"), -float("inf"), True, False):
                with self.subTest(view=view, value=value):
                    self._assert_denied(self._ask(view, [key], [[key, ">", value]]))

    def _seed_created_times(self):
        timestamps = (
            "2024-02-28 23:59:59",
            "2024-02-29 00:00:00",
            "2024-02-29 12:34:56",
            "2024-02-29 23:59:59",
            "2024-03-01 00:00:00",
            "2024-03-01 00:00:01",
        )
        self.fixture.run(
            "UPDATE t_project SET PROJECT_RESEARCH_SERIAL_NO='T01',CREATE_TIME=? WHERE ID=10",
            (timestamps[0],),
        )
        for number, timestamp in enumerate(timestamps[1:], start=2):
            project = 12 + number
            self.fixture.run(
                "INSERT INTO t_project (ID,TENANT_ID,OPERATER_STATUS,PROJECT_NAME,"
                "PROJECT_RESEARCH_SERIAL_NO,CREATE_TIME) VALUES (?,1,1,?,?,?)",
                (project, f"日期项目{number}", f"T{number:02}", timestamp),
            )
            self.fixture.run("INSERT INTO t_project_user VALUES (1,1,?,51)", (project,))
        return [{"项目编号": f"T{number:02}", "创建时间": timestamp}
                for number, timestamp in enumerate(timestamps, start=1)]

    def test_datetime_date_filters_compare_whole_calendar_day(self):
        rows = self._seed_created_times()
        for operator, expected in (
            ("=", rows[1:4]),
            (">", rows[4:]),
            (">=", rows[1:]),
            ("<", rows[:1]),
            ("<=", rows[:4]),
        ):
            with self.subTest(operator=operator):
                result = self._ask(
                    "项目列表", ["项目编号", "创建时间"], [["创建时间", operator, "2024-02-29"]],
                    order=["项目编号", "ASC"],
                )
                self.assertEqual(result["status"], "ok", result)
                # Include original timestamps so a DATE() projection that drops
                # the time cannot accidentally satisfy the calendar-day check.
                self.assertEqual(result["data"], expected)

    def test_datetime_full_timestamp_keeps_exact_comparison(self):
        rows = self._seed_created_times()
        for operator, expected in (("=", rows[2:3]), (">=", rows[2:])):
            with self.subTest(operator=operator):
                result = self._ask(
                    "项目列表", ["项目编号", "创建时间"],
                    [["创建时间", operator, "2024-02-29 12:34:56"]], order=["项目编号", "ASC"],
                )
                self.assertEqual(result["status"], "ok", result)
                self.assertEqual(result["data"], expected)

    def test_datetime_invalid_calendar_dates_are_denied(self):
        for value in ("2023-02-29", "2024-02-30", "2024-13-01", "2024-00-01", "2024-02-00", "0000-01-01"):
            for operator in ("=", ">", ">=", "<", "<="):
                with self.subTest(value=value, operator=operator):
                    self._assert_denied(self._ask("项目列表", ["项目名称"], [["创建时间", operator, value]]))

    def test_model_cannot_override_datetime_field_metadata(self):
        self._assert_denied(self._ask(
            "项目列表", ["项目名称"], [["创建时间", "=", "2024-02-29"]], datetime_fields=[],
        ))


if __name__ == "__main__":
    unittest.main()
