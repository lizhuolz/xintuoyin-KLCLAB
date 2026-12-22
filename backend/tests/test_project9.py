"""Offline project9 tests. No real credentials or enterprise records are needed."""
import json
import os
import sqlite3
import unittest
from unittest.mock import patch

from langchain_core.messages import ToolMessage
from agent.router import route_after_sql_answer
from agent.sql_answer import make_sql_answer_node
from agent.tools.db_operator import sql_tool
from utils.project_access import policy
from utils.project_query import ProjectDB


class MemoryDB:
    """SQLite fixture, including the two independent tenant-bound role links."""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.run = self.conn.execute
        self.conn.executescript("""
        CREATE TABLE t_tenant (ID,ENABLE_STATUS,OPERATER_STATUS,VALID_STATUS);
        INSERT INTO t_tenant VALUES(1,9999,1,9999);
        CREATE TABLE t_enterprise_role (ID,NAME,TENANT_ID,ENABLE_STATUS,OPERATER_STATUS);
        INSERT INTO t_enterprise_role VALUES(7,'演示',1,9999,1);
        CREATE TABLE tb_user_enterprise_role_tenant (TENANT_ID,USER_ID,ENTERPRISE_ROLE_ID);
        INSERT INTO tb_user_enterprise_role_tenant VALUES(1,81,7);
        CREATE TABLE tb_enterprise_role_menu_tenant (TENANT_ID,ENTERPRISE_ROLE_ID,ENTERPRISE_MENU_ID);
        CREATE TABLE t_enterprise_menu (ID,CODE,ENABLE_STATUS,OPERATER_STATUS,VIEW_STATUS,NAME,PARENT_ID);
        CREATE TABLE t_staff (ID,TENANT_ID,BELONG_USER_ID,ENABLE_STATUS,OPERATER_STATUS,
            EXIST_WORK_STATUS,LOCK_STATUS,ROLE_STATUS,FULL_NAME,WORK_NUM,DEPT_NAME,EMPLOYMENT_METHOD,PHONES);
        INSERT INTO t_staff VALUES(51,1,81,9999,1,9999,7777,9999,'示例甲','A01','一部','全职','HIDDEN');
        INSERT INTO t_staff VALUES(52,1,82,9999,1,9999,7777,9999,'非成员','A02','二部','兼职','HIDDEN');
        CREATE TABLE t_project (ID,TENANT_ID,OPERATER_STATUS,PROJECT_NAME,PROJECT_RESEARCH_SERIAL_NO,
            PROJECT_TYPE,PROJECT_MANAGER_NAMES,PROJECT_STATUS,CREATE_TIME,GENERAL_BUDGET,START_DATE,END_DATE);
        INSERT INTO t_project VALUES(10,1,1,'示例项目','P01',2,'甲',1,'2025-01-01',800,'2025-01-01','2027-02-01');
        INSERT INTO t_project (ID,TENANT_ID,OPERATER_STATUS,PROJECT_NAME) VALUES
            (11,1,1,'其他项目'),(12,2,1,'其他租户'),(13,1,-1,'已删除');
        CREATE TABLE t_project_user (TENANT_ID,OPERATER_STATUS,PROJECT_ID,STAFF_ID);
        INSERT INTO t_project_user VALUES(1,1,10,51),(1,2,10,51),(2,1,12,51),(1,-1,11,51);
        CREATE TABLE t_project_user_r_d_time (TENANT_ID,OPERATER_STATUS,PROJECT_ID,STAFF_ID,DATE,R_D_HOUR);
        INSERT INTO t_project_user_r_d_time VALUES (1,1,10,51,'2026-01-02',6),(1,1,10,52,'2026-01-02',98),
            (1,1,11,51,'2026-01-02',97),(2,1,10,51,'2026-01-02',96),(1,-1,10,51,'2026-01-02',95);
        CREATE TABLE t_project_results (TENANT_ID,OPERATER_STATUS,PROJECT_ID,NAME,CERTIFICATE_NO,TYPE,OBTAIN_TIME);
        INSERT INTO t_project_results VALUES(1,1,10,'示例成果','C01',1,'2026-01-02');
        CREATE TABLE t_project_acceptance (TENANT_ID,OPERATER_STATUS,PROJECT_ID,ACCEPTANCE_TIME,ACCEPTANCE_FULL_NAME,
            ACCEPTANCE_CONTENT,ACCEPTANCE_CONCLUSION);
        INSERT INTO t_project_acceptance VALUES(1,1,10,'2026-01-02','验收员','验收内容','通过');
        CREATE TABLE t_project_other (TENANT_ID,OPERATER_STATUS,PROJECT_ID,REPORT_TIME,REPORT_TITLE,REPORT_REMARK);
        INSERT INTO t_project_other VALUES(1,1,10,'2026-01-02','示例报告','示例备注');
        CREATE TABLE t_project_budget (TENANT_ID,OPERATER_STATUS,PROJECT_ID,DATE,PERSONNEL_LABOR_COSTS,
            DIRECT_INVESTMENT_COST,FIXED_ASSETS_DEPRECIATION_FEE,INTANGIBLE_ASSETS_AMORTIZATION_FEE,
            NEW_PRODUCT_DESIGN_FEE,OTHER_RELATED_FEE,COMMISSION_R_D_FEE);
        INSERT INTO t_project_budget VALUES(1,1,10,'2026-01-01',10,20,30,40,50,60,70);
        """)
        for kind, label in (("fixed", "设备"), ("intangible", "软件")):
            key = kind.upper() + "_ASSETS_ID"
            self.conn.executescript(f"""
            CREATE TABLE t_{kind}_assets (ID,TENANT_ID,OPERATER_STATUS,NAME,CODE);
            INSERT INTO t_{kind}_assets VALUES(31,1,1,'{label}','Z01');
            CREATE TABLE t_project_{kind}_assets (TENANT_ID,OPERATER_STATUS,PROJECT_ID,{key});
            INSERT INTO t_project_{kind}_assets VALUES(1,1,10,31);
            CREATE TABLE t_project_{kind}_assets_work_time (TENANT_ID,OPERATER_STATUS,PROJECT_ID,{key},DATE,R_D_HOUR);
            INSERT INTO t_project_{kind}_assets_work_time VALUES(1,1,10,31,'2026-01-02',5);
            """)
        for table, in self.run("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
            if table in policy()["tables"] and not any(
                    row[1] == "ID" for row in self.run(f"PRAGMA table_info({table})")):
                self.run(f"ALTER TABLE {table} ADD COLUMN ID INTEGER")
                self.run(f"UPDATE {table} SET ID=rowid")
        for key, code in policy()["menu_codes"].items():
            self.run("INSERT INTO t_enterprise_menu VALUES (?,?,9999,1,9999,NULL,NULL)", (int(key), code))
        self.columns = {name: {r[1] for r in self.run(f"PRAGMA table_info({name})")}
                        for name, in self.run("SELECT name FROM sqlite_master WHERE type='table'")}

    def grant(self, *menus):
        self.run("DELETE FROM tb_enterprise_role_menu_tenant")
        for key in menus:
            self.run("INSERT INTO tb_enterprise_role_menu_tenant VALUES (1,7,?)", (key,))

    def initialize(self, db):
        db.conn = self
        db.table_columns = self.columns
        db.detailed_comments = {}
        db.semantic_catalog = {}
        db._known_database_tables = set(self.columns)
        db._typed_contract = db._compiled_query = None
        db._load_project_access()

    def ping(self, **options):
        pass

    def cursor(self):
        conn = self.conn

        class Cursor:
            def __enter__(self):
                self.c = conn.cursor()
                return self

            def __exit__(self, *args):
                self.c.close()

            def execute(self, sql, args=None):
                if args is None:
                    import sqlglot
                    sql = sqlglot.transpile(sql, read="mysql", write="sqlite")[0]
                self.c.execute(sql.replace("%s", "?"), args or ())
                self.description = self.c.description

            def fetchall(self):
                return self.c.fetchall()

            def fetchmany(self, n):
                return self.c.fetchmany(n)

        return Cursor()


def invoke_tool(question, role="user"):
    user = {"role": role, "tenant_id": 1, "staff_id": 51, "user_id": 81,
            "permission_ids": [42, 179, 240, 250]}
    return json.loads(sql_tool.invoke({"question": question}, config={"configurable": {"sql_user": user}}))


class ProjectAgentTests(unittest.TestCase):
    def setUp(self):
        self.m = MemoryDB()
        self.addCleanup(self.m.conn.close)
        self.m.grant(42)
        for context in (
            patch.dict(os.environ, XTY_SQL_PERMISSION_MODE="project9"),
            patch.object(ProjectDB, "_initialize", lambda db, *a: self.m.initialize(db)),
        ):
            context.start()
            self.addCleanup(context.stop)

    def ask(self, sql, question="统计", role="user"):
        with patch.object(ProjectDB, "select_table", return_value=["t_project"]), \
                patch.object(ProjectDB, "generate_sql", return_value=sql):
            return invoke_tool(question, role)

    def denied(self, result):
        self.assertEqual(result["status"], "denied", result)
        self.assertIs(result["project9"], True)
        self.assertIs(result["Access_check"], False)
        self.assertNotIn("query_executed", result)
        self.assertNotIn("data", result)
        message = ToolMessage(content=json.dumps(result), name="sql_tool", tool_call_id="1")
        state = {"messages": [message]}
        self.assertEqual(route_after_sql_answer(state), "end")
        reply = make_sql_answer_node()(state)["messages"][-1]
        self.assertEqual(reply.content, result["message"])

    def public_admin(self):
        self.m.run("UPDATE t_enterprise_role SET TENANT_ID=0, ID=1, NAME='超级管理员'")
        for table in ("tb_user_enterprise_role_tenant", "tb_enterprise_role_menu_tenant"):
            self.m.run(f"UPDATE {table} SET ENTERPRISE_ROLE_ID=1")

    def test_public_admin_requires_session_and_binding(self):
        sql = "SELECT PROJECT_NAME FROM t_project ORDER BY ID"
        self.m.run("UPDATE t_enterprise_role SET NAME='超级管理员'")
        self.assertEqual(self.ask(sql, role="enterprise_admin")["rowcount"], 1)
        self.public_admin()
        self.assertEqual(self.ask(sql)["rowcount"], 1)
        self.m.run("DELETE FROM t_project_user")
        self.denied(self.ask(sql))
        result = self.ask(sql, role="enterprise_admin")
        self.assertEqual(result["data"], [{"PROJECT_NAME": "示例项目"}, {"PROJECT_NAME": "其他项目"}])
        self.denied(self.ask("SELECT DATE FROM t_project_budget", role="enterprise_admin"))
        self.m.run("UPDATE t_staff SET BELONG_USER_ID=82 WHERE ID=51")
        self.denied(self.ask(sql, role="enterprise_admin"))

    def test_admin_membership_cannot_override_tenant_or_fields(self):
        self.m.grant(42, 179)
        self.public_admin()
        self.denied(self.ask("SELECT PHONES FROM t_staff", role="enterprise_admin"))
        result = self.ask("SELECT R_D_HOUR FROM t_project_user_r_d_time", role="enterprise_admin")
        self.assertEqual(result["data"], [{"R_D_HOUR": 6}])
        self.m.run("UPDATE tb_enterprise_role_menu_tenant SET TENANT_ID=2")
        self.denied(self.ask("SELECT PROJECT_NAME FROM t_project", role="enterprise_admin"))

    def test_all_menu_pairs_with_real_sql(self):
        join = " JOIN t_project p ON p.ID=d.PROJECT_ID WHERE p.PROJECT_RESEARCH_SERIAL_NO='P01'"
        cases = [
            (42, "项目", "SELECT PROJECT_NAME FROM t_project", "示例项目"),
            (179, "人员工时", "SELECT DEPT_NAME FROM t_staff", "一部"),
            (198, "固定资产工时", "SELECT NAME FROM t_fixed_assets", "设备"),
            (207, "无形资产工时", "SELECT NAME FROM t_intangible_assets", "软件"),
            (227, "成果", "SELECT d.CERTIFICATE_NO FROM t_project_results d" + join
             + " AND d.NAME='示例成果'", "C01"),
            (231, "验收", "SELECT d.ACCEPTANCE_CONCLUSION FROM t_project_acceptance d" + join
             + " AND d.ACCEPTANCE_TIME='2026-01-02'", "通过"),
            (235, "其他文件", "SELECT d.REPORT_REMARK FROM t_project_other d" + join
             + " AND d.REPORT_TITLE='示例报告'", "示例备注"),
            (240, "月度预算", "SELECT d.PERSONNEL_LABOR_COSTS FROM t_project_budget d" + join, 10),
            (250, "工时分摊", "SELECT EMPLOYMENT_METHOD FROM t_staff", "全职"),
            (250, "工时分摊", "SELECT NAME FROM t_fixed_assets", "设备"),
            (250, "工时分摊", "SELECT NAME FROM t_intangible_assets", "软件"),
        ]
        all_ids = {int(mid) for mid in policy()["menu_codes"]}
        self.assertEqual({item[0] for item in cases}, all_ids)
        for mid, question, sql, value in cases:
            with self.subTest(menu=mid, sql=sql):
                self.m.grant(mid)
                result = self.ask(sql, question)
                self.assertEqual(result["status"], "ok", result)
                self.assertTrue(result["query_executed"])
                self.assertNotIn("project9", result)
                self.assertNotIn("executed_sql", result)
                self.assertEqual([list(row.values()) for row in result["data"]], [[value]])
                self.m.grant(*(all_ids - {mid}))
                self.denied(self.ask(sql, question))

    def test_contexts_never_grant_another_menu(self):
        self.m.grant(42, 179, 250)
        for context, allowed, blocked in (("工时表", "DEPT_NAME", "EMPLOYMENT_METHOD"),
                                          ("研发工时分摊", "EMPLOYMENT_METHOD", "DEPT_NAME")):
            self.assertEqual(self.ask(f"SELECT {allowed} FROM t_staff", context)["rowcount"], 1)
            for expr in (f"SELECT {blocked} FROM t_staff", f"SELECT FULL_NAME FROM t_staff ORDER BY {blocked}",
                         f"SELECT FULL_NAME FROM t_staff WHERE {blocked} IS NOT NULL"):
                self.denied(self.ask(expr, context))

    def test_invalid_or_reassigned_login_denied(self):
        sql = "SELECT PROJECT_NAME FROM t_project"
        self.denied(self.ask(sql, role="guest"))
        for mutation in (
                "UPDATE t_enterprise_role SET ENABLE_STATUS=0",
                "UPDATE t_enterprise_menu SET CODE='other'",
                "UPDATE tb_enterprise_role_menu_tenant SET TENANT_ID=2",
                "UPDATE tb_user_enterprise_role_tenant SET TENANT_ID=2",
                "UPDATE t_enterprise_role SET TENANT_ID=2",
                "UPDATE t_tenant SET VALID_STATUS=0",
                "UPDATE t_staff SET LOCK_STATUS=9999",
                "UPDATE t_staff SET EXIST_WORK_STATUS=7777",
                "UPDATE t_enterprise_menu SET OPERATER_STATUS=-1"):
            with self.subTest(mutation=mutation):
                self.m.run("SAVEPOINT changed")
                self.m.run(mutation)
                self.denied(self.ask(sql))
                self.m.run("ROLLBACK TO changed")
                self.m.run("RELEASE changed")

    def test_revocation_between_generation_and_execution(self):
        for mutation in ["DELETE FROM tb_enterprise_role_menu_tenant", "DELETE FROM t_project_user"]:
            with self.subTest(mutation=mutation):
                self.m.run("SAVEPOINT changed")

                def revoke(*args, **kwargs):
                    self.m.run(mutation)
                    return "SELECT PROJECT_NAME FROM t_project"

                with patch.object(ProjectDB, "select_table", return_value=["t_project"]), \
                        patch.object(ProjectDB, "generate_sql", side_effect=revoke):
                    self.denied(invoke_tool("项目"))
                self.m.run("ROLLBACK TO changed")
                self.m.run("RELEASE changed")

    def test_unknown_mode_and_query_failure_stop(self):
        with patch.dict(os.environ, XTY_SQL_PERMISSION_MODE="typo"):
            self.denied(invoke_tool("项目"))
        with patch.object(ProjectDB, "select_table", side_effect=ValueError):
            self.denied(invoke_tool("项目"))

    def test_generation_retry_keeps_guard(self):
        sql = ["SELECT ID AS 项目编号, PROJECT_NAME FROM t_project",
               "SELECT PROJECT_RESEARCH_SERIAL_NO AS 项目编号, PROJECT_NAME FROM t_project"]
        with patch.object(ProjectDB, "select_table", return_value=["t_project"]), \
                patch.object(ProjectDB, "generate_sql", side_effect=sql) as model:
            result = invoke_tool("查询项目编号和名称")
            self.assertEqual(model.call_count, 2)
            self.assertEqual(result["data"][0]["项目编号"], "P01")
