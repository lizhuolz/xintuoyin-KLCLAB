"""Exercise SQL structures, field lineage, business scope and calendar grain."""
import unittest
from unittest.mock import patch

from test_project9 import MemoryDB
from utils.project_query import ProjectDB


class ProjectQueryBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.m = MemoryDB()
        self.addCleanup(self.m.conn.close)
        self.m.grant(42, 179, 198, 207, 227, 231, 235, 240, 250)
        with patch.object(ProjectDB, "_initialize", lambda db, *a: self.m.initialize(db)):
            self.db = ProjectDB(tenant_id=1, staff_id=51, authenticated_user_id=81)
        self.query = self.db.execute_sql

    def rejected(self, sql):
        result = self.query(sql)
        self.assertEqual(result.get("status"), "denied", (sql, result))
        self.assertNotIn("data", result)
        self.assertNotIn("query_executed", result)

    def rows(self, sql):
        result = self.query(sql)
        self.assertIn(result.get("status"), ("empty", "ok"), (sql, result))
        self.assertNotIn("executed_sql", result)
        self.assertTrue(result["query_executed"])
        return [tuple(row.values()) for row in result["data"]]

    def test_business_queries_not_limited_to_templates(self):
        for sql, expected in [
            ("SELECT PROJECT_STATUS, SUM(GENERAL_BUDGET) b FROM t_project GROUP BY PROJECT_STATUS "
             "HAVING SUM(GENERAL_BUDGET)>0 ORDER BY b DESC LIMIT 2", [(1, 800)]),
            ("WITH x AS (SELECT PROJECT_TYPE k, COUNT(*) n FROM t_project GROUP BY PROJECT_TYPE) "
             "SELECT k,n FROM x WHERE n>0", [(2, 1)]),
            ("SELECT PROJECT_NAME, DENSE_RANK() OVER (ORDER BY GENERAL_BUDGET DESC) r FROM t_project",
             [("示例项目", 1)]),
            ("SELECT p.PROJECT_NAME FROM t_project p WHERE EXISTS "
             "(SELECT 1 FROM t_project_user u WHERE u.PROJECT_ID=p.ID)", [("示例项目",)]),
            ("SELECT PROJECT_NAME FROM t_project UNION ALL SELECT PROJECT_NAME FROM t_project "
             "WHERE TENANT_ID=2", [("示例项目",)]),
            ("SELECT p.PROJECT_NAME,SUM(w.R_D_HOUR) FROM t_project p "
             "JOIN t_project_user_r_d_time w ON w.PROJECT_ID=p.ID GROUP BY p.PROJECT_NAME",
             [("示例项目", 6)]),
            ("SELECT COUNT(DISTINCT STAFF_ID) FROM t_project_user", [(1,)]),
        ]:
            with self.subTest(sql=sql):
                self.assertEqual(self.rows(sql), expected)

    def test_private_key_hidden_in_rows_and_result_metadata(self):
        for sql in (
                "SELECT ID AS secret, PROJECT_NAME FROM t_project ORDER BY ID",
                "SELECT DISTINCT PROJECT_NAME, ID FROM t_project",
                "WITH x AS (SELECT ID n, PROJECT_NAME title FROM t_project) SELECT n,title FROM x",
                "SELECT title, n FROM (SELECT ID n, PROJECT_NAME title FROM t_project) x",
                "SELECT p.PROJECT_NAME FROM t_project p JOIN "
                "(SELECT DISTINCT PROJECT_ID AS k FROM t_project_user) x ON p.ID=x.k"):
            with self.subTest(sql=sql):
                result = self.query(sql)
                self.assertEqual(len(result.get("fields", [])), 1, result)
                self.assertEqual([list(x.values()) for x in result["data"]], [["示例项目"]])
                self.assertNotIn("executed_sql", result)

    def test_expressions_cannot_reveal_private_keys(self):
        for sql in ("SELECT ID FROM t_project", "SELECT ID+1 AS n FROM t_project",
                    "SELECT MAX(ID) FROM t_project", "SELECT TENANT_ID FROM t_project",
                    "SELECT CONCAT('x',ID) FROM t_project",
                    "WITH x AS (SELECT ID n FROM t_project) SELECT n+1 FROM x",
                    "SELECT (SELECT ID FROM t_project LIMIT 1) FROM t_project"):
            with self.subTest(sql=sql):
                self.rejected(sql)

    def test_disallowed_fields_in_all_clauses(self):
        for sql in ("SELECT * FROM t_staff", "SELECT s.* FROM t_staff s",
                    "SELECT PHONES AS FULL_NAME FROM t_staff",
                    "SELECT FULL_NAME FROM t_staff WHERE PHONES='HIDDEN'",
                    "SELECT FULL_NAME FROM t_staff ORDER BY PHONES",
                    "SELECT COUNT(*) FROM t_staff GROUP BY PHONES",
                    "SELECT COUNT(*) FROM t_staff HAVING MAX(PHONES) IS NOT NULL",
                    "SELECT COUNT(*) OVER(PARTITION BY PHONES) FROM t_staff",
                    "SELECT COALESCE(PHONES,FULL_NAME) FROM t_staff",
                    "SELECT FULL_NAME FROM t_staff UNION ALL SELECT PHONES FROM t_staff",
                    "WITH x AS (SELECT PHONES n FROM t_staff) SELECT n FROM x",
                    "SELECT FULL_NAME FROM t_staff s JOIN t_project p ON s.PHONES=p.PROJECT_NAME",
                    "SELECT FULL_NAME FROM t_staff s WHERE EXISTS "
                    "(SELECT 1 FROM t_project p WHERE p.PROJECT_NAME=s.PHONES)"):
            with self.subTest(sql=sql):
                self.rejected(sql)

    def test_unmapped_and_invalid_sources(self):
        for sql in ("SELECT NAME FROM t_enterprise_role", "SELECT PROJECT_NAME FROM t_project; SELECT 1",
                    "SELECT PROJECT_NAME FROM other.t_project",
                    "SELECT PROJECT_NAME FROM t_project p JOIN t_project q USING (ID)",
                    "WITH t_project AS (SELECT FULL_NAME FROM t_staff) SELECT FULL_NAME FROM t_project",
                    "SELECT 1", "UPDATE t_project SET PROJECT_STATUS=2"):
            with self.subTest(sql=sql):
                self.rejected(sql)

    def test_detail_requires_single_record_in_visible_project(self):
        sql = ("SELECT d.CERTIFICATE_NO FROM t_project_results d JOIN t_project p ON d.PROJECT_ID=p.ID "
               "WHERE p.PROJECT_RESEARCH_SERIAL_NO='P01'")
        self.rejected(sql)
        self.rejected(sql + " AND d.NAME LIKE '示例%'")
        self.rejected(sql + " AND (d.NAME='示例成果' OR 1=1)")
        sql += " AND d.NAME='示例成果'"
        self.assertEqual(self.rows(sql), [("C01",)])
        self.m.run("INSERT INTO t_project_results SELECT * FROM t_project_results")
        self.assertEqual(self.rows(sql + " LIMIT 1"), [])

    def test_independent_budget_scope_and_calendar_grain(self):
        self.m.grant(240)
        self.m.run("UPDATE t_project_budget SET DATE='2026-01-19', PERSONNEL_LABOR_COSTS=10.25")
        self.assertEqual(self.rows("SELECT DATE,PERSONNEL_LABOR_COSTS FROM t_project_budget "
                                   "WHERE PERSONNEL_LABOR_COSTS>10.2"), [("2026-01-01", 10.25)])
        base = " FROM t_project_budget b JOIN t_project p ON b.PROJECT_ID=p.ID"
        exact = base + " WHERE p.PROJECT_RESEARCH_SERIAL_NO='P01'"
        self.assertEqual(self.rows("SELECT b.PERSONNEL_LABOR_COSTS" + exact), [(10.25,)])
        self.rejected("SELECT p.PROJECT_NAME" + exact)
        self.rejected("SELECT p.GENERAL_BUDGET" + exact)
        self.rejected("SELECT b.DATE" + base + " WHERE p.PROJECT_NAME LIKE '示例%'")
        self.rejected("SELECT b.DATE" + exact + " ORDER BY p.PROJECT_NAME")
        self.rejected("SELECT b.DATE" + base)
        self.rejected("SELECT COUNT(*) FROM t_project")

    def test_decimal_worktime_calendar_and_timestamp(self):
        self.m.run("UPDATE t_project_user_r_d_time SET R_D_HOUR=6.125 WHERE R_D_HOUR=6")
        self.assertEqual(self.rows("SELECT R_D_HOUR FROM t_project_user_r_d_time "
                                   "WHERE R_D_HOUR>=6.12 AND R_D_HOUR<6.13"), [(6.125,)])
        self.m.run("UPDATE t_project SET CREATE_TIME='2026-01-02 21:11:12' WHERE ID=10")
        self.assertEqual(self.rows("SELECT PROJECT_NAME FROM t_project WHERE "
                                   "CREATE_TIME>='2026-01-02' AND CREATE_TIME<'2026-01-03'"), [("示例项目",)])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM t_project WHERE "
                                   "CREATE_TIME='2026-01-02 21:11:11'"), [(0,)])

    def test_truncation_applies_after_filtering(self):
        self.m.conn.executemany("INSERT INTO t_project_user (TENANT_ID,OPERATER_STATUS,PROJECT_ID,STAFF_ID) VALUES (1,1,10,51)", [()] * 1000)
        result = self.query("SELECT COUNT(*) OVER () n FROM t_project_user")
        self.assertTrue(result["truncated"])
        self.assertEqual(result["rowcount"], 1000)
        self.assertEqual(result["data"][0]["n"], 1002)


class ActiveProjectScopeTests(unittest.TestCase):
    def setUp(self):
        self.fixture = MemoryDB()
        self.addCleanup(self.fixture.conn.close)
        self.fixture.grant(42, 179, 198, 240)
        # Project 10 is assigned, 11 unassigned, 12 foreign, 13 deleted, 99 missing.
        self.fixture.conn.executescript("""
            UPDATE t_enterprise_role SET TENANT_ID=0, ID=1, NAME='超级管理员';
            UPDATE tb_user_enterprise_role_tenant SET ENTERPRISE_ROLE_ID=1;
            UPDATE tb_enterprise_role_menu_tenant SET ENTERPRISE_ROLE_ID=1;
            INSERT INTO t_project_budget (TENANT_ID,OPERATER_STATUS,PROJECT_ID,PERSONNEL_LABOR_COSTS)
                VALUES (1,1,11,13), (1,1,12,50), (1,1,13,100), (1,1,99,200);
            INSERT INTO t_project_user (TENANT_ID,OPERATER_STATUS,PROJECT_ID,STAFF_ID)
                VALUES (1,1,13,52);
            INSERT INTO t_fixed_assets VALUES (32,1,1,'已撤项目设备','Z02');
            INSERT INTO t_project_fixed_assets (TENANT_ID,OPERATER_STATUS,PROJECT_ID,FIXED_ASSETS_ID)
                VALUES (1,1,13,32);
        """)

    def database(self, admin):
        with patch.object(ProjectDB, "_initialize", lambda db, *args: self.fixture.initialize(db)):
            db = ProjectDB(tenant_id=1, staff_id=51, authenticated_user_id=81, allow_all_projects=admin)
        self.addCleanup(db.close)
        return db

    def test_unjoined_budget_includes_only_visible_live_projects(self):
        for admin, expected in ((True, 23), (False, 10)):
            with self.subTest(admin=admin):
                result = self.database(admin).execute_sql(
                    "SELECT SUM(PERSONNEL_LABOR_COSTS) AS total FROM t_project_budget")
                self.assertEqual(result["data"], [{"total": expected}])

    def test_admin_excludes_dimensions_linked_only_to_deleted_projects(self):
        db = self.database(True)
        for table, column, value in (("t_staff", "FULL_NAME", "示例甲"), ("t_fixed_assets", "NAME", "设备")):
            with self.subTest(table=table):
                result = db.execute_sql(f"SELECT {column} FROM {table}")
                self.assertEqual(result["data"], [{column: value}])
