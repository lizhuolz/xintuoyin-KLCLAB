"""Four-table contract tests. The grants fixture has no staff, package or tenant table."""
import json
import os
import sqlite3
import unittest
from unittest.mock import patch

from agent.tools.db_operator import sql_tool
from test_project9 import MemoryDB
from utils.project_access import policy, resolve_grants
from utils.project_query import ProjectDB
from utils.sql_permissions import SQLAccessDenied


class FourTableGrants(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.run = self.db.execute
        self.db.executescript("""
        CREATE TABLE tb_user_enterprise_role_tenant (TENANT_ID,USER_ID,ENTERPRISE_ROLE_ID);
        CREATE TABLE t_enterprise_role (ID,NAME,TENANT_ID,OPERATER_STATUS,ENABLE_STATUS);
        CREATE TABLE tb_enterprise_role_menu_tenant (TENANT_ID,ENTERPRISE_ROLE_ID,ENTERPRISE_MENU_ID);
        CREATE TABLE t_enterprise_menu (ID,NAME,CODE,PARENT_ID,OPERATER_STATUS,ENABLE_STATUS,VIEW_STATUS);
        INSERT INTO tb_user_enterprise_role_tenant VALUES (1,81,7),(2,81,8),(1,51,9);
        INSERT INTO t_enterprise_role VALUES (7,'演示',1,1,9999),(8,'演示',2,1,9999),(9,'演示',1,1,9999);
        INSERT INTO tb_enterprise_role_menu_tenant VALUES (1,7,240),(2,7,42),(2,8,179),(1,9,250);
        """)
        for key, code in policy()["menu_codes"].items():
            self.run("INSERT INTO t_enterprise_menu VALUES (?,?,?,42,2,9999,9999)",
                     (int(key), "菜单" + key, code))
        self.calls = []

    def read(self, sql, args):
        self.calls.append(args)
        return self.run(sql.replace("%s", "?"), args).fetchall()

    def grants(self, user=81, tenant=1):
        return resolve_grants(self.read, user_id=user, tenant_id=tenant)

    def test_only_user_and_tenant_exactly_once(self):
        grants = self.grants("81", "1")
        self.assertEqual(self.calls, [(81, 1)])
        self.assertEqual(grants.role_id, 7)
        self.assertEqual(grants.menu_codes, {(240, "projectManage:projectList:budget")})
        self.assertFalse(grants.all_projects_eligible)

    def test_same_user_two_tenants_and_wrong_tenant_menu_link(self):
        self.assertEqual(self.grants().menus, {240})
        self.assertEqual(self.grants(81, 2).menus, {179})
        self.assertEqual(self.grants(51, 1).menus, {250})
        with self.assertRaises(SQLAccessDenied):
            self.grants(51, 2)

    def test_invalid_ids_never_reach_database(self):
        for invalid in (None, False, 0, -9, "1.5", "null"):
            for pair in ((invalid, 1), (81, invalid)):
                with self.subTest(pair=pair), self.assertRaises(SQLAccessDenied):
                    self.grants(*pair)
        self.assertFalse(self.calls)

    def test_exact_menu_assignments_and_revoke_on_next_read(self):
        for key in policy()["menu_codes"]:
            self.run("UPDATE tb_enterprise_role_menu_tenant SET ENTERPRISE_MENU_ID=? WHERE TENANT_ID=1 AND ENTERPRISE_ROLE_ID=7",
                     (int(key),))
            self.assertEqual(self.grants().menus, {int(key)})
        self.run("DELETE FROM tb_enterprise_role_menu_tenant WHERE TENANT_ID=1")
        with self.assertRaises(SQLAccessDenied):
            self.grants()

    def test_visibility_and_hierarchy_are_not_permissions(self):
        self.run("UPDATE t_enterprise_menu SET VIEW_STATUS=0 WHERE ID=240")
        self.assertEqual(self.grants().menus, {240})
        self.run("UPDATE t_enterprise_menu SET PARENT_ID=240 WHERE ID=42")
        self.assertEqual(self.grants().menus, {240})

    def test_multi_role_fails_even_when_one_role_has_no_menus(self):
        self.run("INSERT INTO t_enterprise_role VALUES(12,'第二个角色',1,1,9999)")
        self.run("INSERT INTO tb_user_enterprise_role_tenant VALUES(1,81,12)")
        with self.assertRaises(SQLAccessDenied):
            self.grants()
        self.run("INSERT INTO tb_enterprise_role_menu_tenant VALUES(1,12,42)")
        with self.assertRaises(SQLAccessDenied):
            self.grants()

    def test_other_unconfirmed_global_role_does_not_grant(self):
        self.run("UPDATE t_enterprise_role SET NAME='超级管理员' WHERE ID=7")
        self.assertFalse(self.grants().all_projects_eligible)
        self.run("UPDATE t_enterprise_role SET TENANT_ID=0 WHERE ID=7")
        with self.assertRaises(SQLAccessDenied):
            self.grants()
        with patch.dict(policy()["role_rules"], shared_roles=[[0, 7]]):
            self.assertFalse(self.grants().all_projects_eligible)
            self.assertEqual(self.grants().menus, {240})

    def test_orphans_codes_and_status(self):
        for mutation in (
                "UPDATE t_enterprise_menu SET ENABLE_STATUS=0 WHERE ID=240",
                "UPDATE t_enterprise_role SET OPERATER_STATUS=-1 WHERE ID=7",
                "UPDATE t_enterprise_menu SET CODE='wrong' WHERE ID=240",
                "DELETE FROM t_enterprise_role WHERE ID=7", "DELETE FROM t_enterprise_menu WHERE ID=240"):
            self.run("SAVEPOINT disabled")
            self.run(mutation)
            with self.subTest(mutation=mutation), self.assertRaises(SQLAccessDenied):
                self.grants()
            self.run("ROLLBACK TO disabled")
            self.run("RELEASE disabled")


class ProjectIdentityGuard(unittest.TestCase):
    def test_staff_binding_and_missing_login_fail_even_with_valid_menu(self):
        fixture = MemoryDB()
        self.addCleanup(fixture.conn.close)
        fixture.grant(42)
        fixture.run("INSERT INTO tb_user_enterprise_role_tenant VALUES (1,82,7)")
        user = {"role": "user", "tenant_id": 1, "staff_id": 51, "permission_ids": [42]}
        with patch.dict(os.environ, XTY_SQL_PERMISSION_MODE="project9"), \
                patch.object(ProjectDB, "_initialize", lambda db, *args: fixture.initialize(db)), \
                patch.object(ProjectDB, "select_table", return_value=["t_project"]), patch.object(ProjectDB, "generate_sql", return_value="SELECT PROJECT_NAME FROM t_project"):
            for extra, expected in (({}, "denied"), ({"user_id": 82}, "denied"), ({"user_id": 81}, "ok")):
                scope = dict(user, **extra)
                raw = sql_tool.invoke({"question": "项目"}, config={"configurable": {"sql_user": scope}})
                self.assertEqual(json.loads(raw)["status"], expected)


if __name__ == "__main__":
    unittest.main()
