"""Server-side grants for the isolated project-query demo. No client permission IDs."""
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
    views = config["views"]
    if (config["version"] != 1 or not codes or
            {str(v["menu"]) for v in views.values()} != set(codes)):
        raise ValueError("项目查询配置不完整")
    for view in views.values():
        if (not view["fields"] or any(not re.fullmatch(r'[\w]+', k) for k in view["fields"])
                or not set(view.get("detail_keys", ())) <= view["fields"].keys()
                or not isinstance(view.get("datetime_fields", []), list)
                or not set(view.get("datetime_fields", ())) <= view["fields"].keys()):
            raise ValueError("项目查询字段配置无效")
    return config


# Role definitions may be shared (tenant 0). Both binding tables MUST use the
# actual tenant. Match the live plan, not roleName from the five-minute cache.
_GRANTS = """
SELECT DISTINCT ur.ENTERPRISE_ROLE_ID AS role_id, r.NAME AS role_name, r.TENANT_ID AS role_tenant,
       m.ID AS menu_id, m.CODE AS menu_code
FROM t_staff s
JOIN t_tenant t ON t.ID=s.TENANT_ID
JOIN tb_user_enterprise_role_tenant ur
  ON ur.TENANT_ID=s.TENANT_ID AND ur.USER_ID=s.BELONG_USER_ID
JOIN t_enterprise_role r
  ON r.ID=ur.ENTERPRISE_ROLE_ID AND r.TENANT_ID IN (0,s.TENANT_ID)
JOIN tb_enterprise_role_menu_tenant rm
  ON rm.TENANT_ID=s.TENANT_ID AND rm.ENTERPRISE_ROLE_ID=r.ID
JOIN t_enterprise_menu m ON m.ID=rm.ENTERPRISE_MENU_ID
JOIN t_enterprise_thali pkg ON pkg.ID=t.ENTERPRISE_THALI_ID
JOIN t_enterprise_auth_version v ON v.ID=pkg.ENTERPRISE_AUTH_VERSION_ID
JOIN tb_enterprise_auth_version_menu vm
  ON vm.ENTERPRISE_AUTH_VERSION_ID=v.ID AND vm.ENTERPRISE_MENU_ID=m.ID
WHERE s.TENANT_ID=%s AND s.ID=%s AND s.BELONG_USER_ID=%s
  AND s.OPERATER_STATUS>0 AND s.ENABLE_STATUS=9999
  AND s.ROLE_STATUS=9999 AND s.EXIST_WORK_STATUS=9999 AND s.LOCK_STATUS=7777
  AND t.OPERATER_STATUS>0 AND t.ENABLE_STATUS=9999 AND t.VALID_STATUS=9999
  AND t.ENTERPRISE_THALI_STATUS=9999
  AND CURRENT_TIMESTAMP BETWEEN t.ENTERPRISE_THALI_START_TIME AND t.ENTERPRISE_THALI_END_TIME
  AND pkg.OPERATER_STATUS>0 AND pkg.ENABLE_STATUS=9999
  AND v.OPERATER_STATUS>0 AND v.ENABLE_STATUS=9999
  AND r.OPERATER_STATUS>0 AND r.ENABLE_STATUS=9999
  AND m.OPERATER_STATUS>0 AND m.ENABLE_STATUS=9999 AND m.VIEW_STATUS=9999
"""


@dataclass(frozen=True)
class Grants:
    menus: frozenset[int]
    admin: bool


def resolve_grants(db):
    tenant = positive_id(db.tenant_id, "tenant_id")
    staff = positive_id(db.staff_id, "staff_id")
    user = positive_id(db.authenticated_user_id, "user_id")
    rows = db._read_internal(_GRANTS, (tenant, staff, user))
    roles = {(row["role_id"], row["role_name"], row["role_tenant"]) for row in rows}
    if len(roles) != 1:
        raise SQLAccessDenied("未取得唯一有效的项目查询角色")
    codes = policy()["menu_codes"]
    menus = frozenset(int(row["menu_id"]) for row in rows
                      if codes.get(str(row["menu_id"])) and
                      codes[str(row["menu_id"])] == row["menu_code"])
    if not menus:
        raise SQLAccessDenied("当前角色没有项目查询权限")
    # A cached administrator designation alone never grants all projects.
    _, name, owner = next(iter(roles))
    admin = db.permissions.allow_all_projects and name == "超级管理员" and owner == 0
    return Grants(menus, bool(admin))
