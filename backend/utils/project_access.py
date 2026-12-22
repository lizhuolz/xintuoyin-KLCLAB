"""Server-side grants for the project SQL Agent. No client permission IDs."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import json
import re

from utils.sql_permissions import RESOURCE_DIR, SQLAccessDenied, positive_id


@lru_cache(maxsize=1)
def policy():
    config = json.loads((RESOURCE_DIR / "project_queries.json").read_text(encoding="utf-8"))
    codes = config["menu_codes"]
    tables = config["tables"]
    if config["version"] != 2 or not codes or not tables:
        raise ValueError("SQL 权限配置不完整")

    def identifier(name):
        if not isinstance(name, str) or not re.fullmatch("[A-Za-z_][A-Za-z_0-9]*", name):
            raise ValueError("权限配置含有非法标识符")

    referenced = set()
    for name, rule in tables.items():
        identifier(name)
        referenced.update(rule["read"])
        for group in [*rule["read"].values(), rule["keys"], rule.get("locator", []),
                      rule.get("detail", []), rule.get("membership", []), config["predicate_only"]]:
            for column in group:
                identifier(column)
        calendar = rule.get("calendar")
        if calendar:
            identifier(calendar["source"])
            for key in calendar["parts"]:
                identifier(key)
            if (calendar["grain"] not in ("day", "month")
                    or set(calendar["parts"].values()) - {"YEAR", "MONTH", "DAY"}
                    or (calendar["grain"] == "month" and "DAY" in calendar["parts"].values())):
                raise ValueError("日期粒度配置无效")
        if "membership" in rule:
            link, foreign, local = rule["membership"]
            if link not in tables or foreign not in tables[link]["keys"] or local not in rule["keys"]:
                raise ValueError("成员范围关联未配置")
    if referenced != set(codes):
        raise ValueError("权限与字段映射不一致")
    rules = config["role_rules"]
    for status in ("role_enabled", "menu_enabled"):
        if type(rules[status]) is not int:
            raise ValueError("角色或权限点状态配置无效")
    for key in ("shared_roles", "all_project_roles"):
        if not isinstance(rules[key], list) or any(
            not isinstance(pair, list) or len(pair) != 2
            or any(type(n) is not int for n in pair)
            or pair[0] < 0 or pair[1] <= 0 for pair in rules[key]
        ):
            raise ValueError("角色范围配置无效")
    return config


# Both links are scoped to the authenticated tenant. Keep roles with no menus
# in the result so that a second binding cannot silently become a single role.
_GRANTS = """
SELECT DISTINCT ur.ENTERPRISE_ROLE_ID AS role_id, r.NAME AS role_name,
       r.TENANT_ID AS role_tenant, r.OPERATER_STATUS AS role_status,
       r.ENABLE_STATUS AS role_enabled, m.ID AS menu_id, m.CODE AS menu_code,
       m.NAME AS menu_name, m.PARENT_ID AS parent_id,
       m.OPERATER_STATUS AS menu_status, m.ENABLE_STATUS AS menu_enabled
FROM tb_user_enterprise_role_tenant ur
LEFT JOIN t_enterprise_role r ON r.ID=ur.ENTERPRISE_ROLE_ID
LEFT JOIN tb_enterprise_role_menu_tenant rm
  ON rm.TENANT_ID=ur.TENANT_ID AND rm.ENTERPRISE_ROLE_ID=ur.ENTERPRISE_ROLE_ID
LEFT JOIN t_enterprise_menu m ON m.ID=rm.ENTERPRISE_MENU_ID
WHERE ur.USER_ID=%s AND ur.TENANT_ID=%s
"""


@dataclass(frozen=True)
class Grants:
    role_id: int
    role_tenant: int
    menu_codes: frozenset[tuple[int, str]]
    all_projects_eligible: bool

    @property
    def menus(self):
        return frozenset(mid for mid, _ in self.menu_codes)


def resolve_grants(read, *, user_id, tenant_id):
    """Return only directly assigned project menus for one authenticated identity."""
    user = positive_id(user_id, "user_id")
    tenant = positive_id(tenant_id, "tenant_id")
    rows = read(_GRANTS, (user, tenant))
    # No union or implicit choice of a role before SaaS defines this contract.
    roles = {(r["role_tenant"], r["role_id"]) for r in rows}
    if len(roles) != 1:
        raise SQLAccessDenied("未取得唯一的租户角色，不能合并或推断权限")
    owner, role_id = next(iter(roles))
    config = policy()
    rules = config["role_rules"]
    role = [owner, role_id]
    if owner is None or (owner != tenant and role not in rules["shared_roles"]):
        raise SQLAccessDenied("角色归属尚未确认")
    if any((row["role_status"] or 0) <= 0 or row["role_enabled"] != rules["role_enabled"]
           for row in rows):
        raise SQLAccessDenied("当前角色未启用")
    codes = config["menu_codes"]
    assigned = frozenset(
        (int(row["menu_id"]), row["menu_code"]) for row in rows
        if row["menu_id"] is not None
        and (row["menu_status"] or 0) > 0 and row["menu_enabled"] == rules["menu_enabled"]
        and str(row["menu_id"]) in codes and codes[str(row["menu_id"])] == row["menu_code"]
    )
    if not assigned:
        raise SQLAccessDenied("当前角色没有项目查询权限")
    return Grants(role_id, owner, assigned, role in rules["all_project_roles"])
