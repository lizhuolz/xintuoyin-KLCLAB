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
from utils.project_query import ProjectDB, render_report


class MemoryDB:
    """SQLite fixture, including the two independent tenant-bound role links."""

    def __init__(self):
        self.conn = sqlite3.connect(":memory:", check_same_thread=False)
        self.run = self.conn.execute
        self.conn.executescript("""
        CREATE TABLE t_tenant (ID,ENABLE_STATUS,OPERATER_STATUS,VALID_STATUS,ENTERPRISE_THALI_STATUS,
            ENTERPRISE_THALI_ID,ENTERPRISE_THALI_START_TIME,ENTERPRISE_THALI_END_TIME);
        INSERT INTO t_tenant VALUES(1,9999,1,9999,9999,1,'2000-01-01','2099-01-01');
        CREATE TABLE t_enterprise_thali (ID,ENABLE_STATUS,OPERATER_STATUS,ENTERPRISE_AUTH_VERSION_ID);
        INSERT INTO t_enterprise_thali VALUES(1,9999,1,11);
        CREATE TABLE t_enterprise_auth_version (ID,ENABLE_STATUS,OPERATER_STATUS);
        INSERT INTO t_enterprise_auth_version VALUES(11,9999,1);
        CREATE TABLE tb_enterprise_auth_version_menu (ENTERPRISE_AUTH_VERSION_ID,ENTERPRISE_MENU_ID);
        CREATE TABLE t_enterprise_role (ID,NAME,TENANT_ID,ENABLE_STATUS,OPERATER_STATUS);
        INSERT INTO t_enterprise_role VALUES(7,'演示',1,9999,1);
        CREATE TABLE tb_user_enterprise_role_tenant (TENANT_ID,USER_ID,ENTERPRISE_ROLE_ID);
        INSERT INTO tb_user_enterprise_role_tenant VALUES(1,81,7);
        CREATE TABLE tb_enterprise_role_menu_tenant (TENANT_ID,ENTERPRISE_ROLE_ID,ENTERPRISE_MENU_ID);
        CREATE TABLE t_enterprise_menu (ID,CODE,ENABLE_STATUS,OPERATER_STATUS,VIEW_STATUS);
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
        for key, code in policy()["menu_codes"].items():
            self.run("INSERT INTO t_enterprise_menu VALUES (?,?,9999,1,9999)", (int(key), code))
            self.run("INSERT INTO tb_enterprise_auth_version_menu VALUES (11,?)", (int(key),))
        self.columns = {name: {r[1] for r in self.run(f"PRAGMA table_info({name})")}
                        for name, in self.run("SELECT name FROM sqlite_master WHERE type='table'")}

    def grant(self, *menus):
        self.run("DELETE FROM tb_enterprise_role_menu_tenant")
        for key in menus:
            self.run("INSERT INTO tb_enterprise_role_menu_tenant VALUES (1,7,?)", (key,))

    def initialize(self, db):
        db.conn = self
        db.table_columns = self.columns
        db._load_project_access()

    def cursor(self):
        conn = self.conn

        class Cursor:
            def __enter__(self):
                self.c = conn.cursor()
                return self

            def __exit__(self, *args):
                self.c.close()

            def execute(self, sql, args=None):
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


class ProjectTests(unittest.TestCase):
    def setUp(self):
        self.fixture = MemoryDB()
        self.addCleanup(self.fixture.conn.close)
        for context in (patch.dict(os.environ, XTY_SQL_PERMISSION_MODE="project9"),
                        patch.object(ProjectDB, "_initialize", lambda db, *a: self.fixture.initialize(db))):
            context.start()
            self.addCleanup(context.stop)

    def ask(self, name="项目列表", fields=None, role="user", **kwargs):
        plan = dict(view=name, fields=fields if fields is not None else ["项目名称"], **kwargs)
        with patch("utils.project_query._plan", return_value=plan):
            return invoke_tool("测试", role)

    def denied(self, result):
        self.assertEqual(result["status"], "denied", result)
        self.assertFalse(result["Access_check"])
        self.assertNotIn("data", result)
        tool = ToolMessage(content=json.dumps(result), name="sql_tool", tool_call_id="t")
        state = {"messages": [tool]}
        self.assertEqual(route_after_sql_answer(state), "end")
        self.assertEqual(make_sql_answer_node()(state)["messages"][0].content, result["message"])

    def test_all_views_and_missing_grants(self):
        samples = {"成果名称": "示例成果", "验收时间": "2026-01-02", "报告标题": "示例报告"}
        for name, view in policy()["views"].items():
            with self.subTest(name=name):
                mid = view["menu"]
                filters = [["项目编号", "=", "P01"]]
                if "detail_keys" in view:
                    key = view["detail_keys"][0]
                    filters.append([key, "=", samples[key]])
                self.fixture.grant(*({mid} if mid == 250 else {42, mid}))
                result = self.ask(name, list(view["fields"]), where=filters)
                self.assertEqual(result["status"], "ok", result)
                self.assertEqual(result["rowcount"], 1)
                self.assertEqual(result["data"][0]["项目名称"], "示例项目")
                self.assertEqual(result["menu"], mid)
                self.fixture.grant(*(int(k) for k in policy()["menu_codes"] if int(k) != mid))
                result = self.ask(name, list(view["fields"]), where=filters)
                self.denied(result)
                self.assertEqual(result.get("reason"), "missing_menu")

    def test_fields_isolated_even_with_both_grants(self):
        self.fixture.grant(42, 179, 250)
        for view, allowed, blocked in (("人员工时表", "部门", "聘用方式"), ("人员研发工时分摊", "聘用方式", "部门")):
            self.assertEqual(self.ask(view, [allowed])["rowcount"], 1)
            for bad in (blocked, "PHONES", "手机号", "ID", "*", "工资"):
                self.denied(self.ask(view, [bad]))
                self.denied(self.ask(view, ["姓名"], where=[[bad, "=", "x"]]))
                self.denied(self.ask(view, ["姓名"], order=[bad, "ASC"]))

    def test_tenant_membership_and_soft_delete(self):
        self.fixture.grant(42, 179)
        self.assertEqual(self.ask()["data"], [{"项目名称": "示例项目"}])
        self.assertEqual(self.ask("人员工时表", ["研发工时"])["data"], [{"研发工时": 6}])
        self.fixture.run("DELETE FROM t_project_user")
        self.denied(self.ask())

    def test_live_admin_requires_login_role_and_grants(self):
        self.fixture.grant(42)
        self.assertEqual(self.ask(role="enterprise_admin")["rowcount"], 1)
        self.fixture.run("UPDATE t_enterprise_role SET NAME='超级管理员'")
        self.assertEqual(self.ask(role="enterprise_admin")["rowcount"], 1)
        self.fixture.run("UPDATE t_enterprise_role SET TENANT_ID=0")
        self.assertEqual(self.ask()["rowcount"], 1)
        self.assertEqual(self.ask(role="enterprise_admin")["rowcount"], 2)
        self.denied(self.ask("月度预算", ["月度合计"], role="enterprise_admin"))

    def test_budget_projection_and_month(self):
        self.fixture.grant(42, 240)
        self.assertEqual(self.ask(fields=["项目总预算"])["data"], [{"项目总预算": 800}])
        self.assertEqual(self.ask("月度预算", ["月度合计"], where=[["预算月份","=","2026-01"]])["data"],
                         [{"月度合计": 280}])
        self.denied(self.ask("月度预算", ["DATE"]))
        self.denied(self.ask("月度预算", ["实际人工费"]))
        self.fixture.grant(240)
        self.denied(self.ask("月度预算", ["人员人工费"]))

    def test_detail_must_be_unique(self):
        self.fixture.grant(42, 227)
        self.denied(self.ask("成果详情", ["成果证书号"]))
        self.fixture.run("INSERT INTO t_project_results SELECT * FROM t_project_results")
        self.denied(self.ask("成果详情", ["成果证书号"], limit=1,
                             where=[["项目编号","=","P01"], ["成果名称","=","示例成果"]]))

    def test_role_menu_package_and_staff(self):
        self.fixture.grant(42)
        self.denied(self.ask(role="guest"))
        for mutation in (
            "UPDATE t_enterprise_role SET ENABLE_STATUS=0",
            "UPDATE t_enterprise_menu SET CODE='other'",
            "UPDATE tb_enterprise_role_menu_tenant SET TENANT_ID=2",
            "UPDATE tb_user_enterprise_role_tenant SET TENANT_ID=2",
            "UPDATE t_enterprise_role SET TENANT_ID=2",
            "DELETE FROM tb_enterprise_auth_version_menu",
            "UPDATE t_tenant SET ENTERPRISE_THALI_END_TIME='2000-01-02'",
            "UPDATE t_staff SET LOCK_STATUS=9999", "UPDATE t_staff SET EXIST_WORK_STATUS=7777",
            "UPDATE t_enterprise_menu SET OPERATER_STATUS=-1"):
            with self.subTest(mutation=mutation):
                self.fixture.run("SAVEPOINT changed")
                self.fixture.run(mutation)
                self.denied(self.ask())
                self.fixture.run("ROLLBACK TO changed")
                self.fixture.run("RELEASE changed")

    def test_parameters_and_invalid_requests(self):
        self.fixture.grant(42)
        self.assertEqual(self.ask(where=[["项目名称","=","示例'或'其他"]])["status"], "empty")
        for data in ({"where":[["项目编号","LIKE","%"]]}, {"fields":["*"]}, {"limit":True},
                     {"order":["项目名称","invalid"]}, {"sql":"SELECT 1"}, {"view2":"预算"}):
            self.denied(self.ask(**data))
        self.denied(ProjectDB(tenant_id=1, staff_id=51, authenticated_user_id=81).execute_sql("SELECT 1"))

    def test_revocation_during_inference(self):
        self.fixture.grant(42)
        def revoke(*args):
            self.fixture.grant()
            return {"view":"项目列表","fields":["项目名称"]}
        with patch("utils.project_query._plan", side_effect=revoke):
            self.denied(invoke_tool("项目"))

    def test_errors_do_not_fall_back(self):
        self.fixture.grant(42)
        with patch("utils.project_query._plan", side_effect=ValueError):
            self.denied(invoke_tool("项目"))
        with patch.dict(os.environ, XTY_SQL_PERMISSION_MODE="typo"):
            self.denied(invoke_tool("项目"))

    def test_limit_order_and_truncation(self):
        self.fixture.grant(42)
        self.fixture.run("UPDATE t_enterprise_role SET NAME='超级管理员',TENANT_ID=0")
        result = self.ask(fields=["项目总预算"], role="enterprise_admin", limit=1, order=["项目总预算", "DESC"])
        self.assertTrue(result["truncated"])
        self.assertEqual(result["data"], [{"项目总预算": 800}])
        self.assertIn("仅展示", render_report(result))

    def test_render_limited_output(self):
        self.fixture.grant(42)
        self.fixture.run("UPDATE t_project SET PROJECT_NAME='<b>|abc' WHERE ID=10")
        report = self.ask()
        self.assertIn("&lt;b&gt;",render_report(report))
        self.assertNotIn("<b>",render_report(report))


if __name__ == "__main__":
    unittest.main()
