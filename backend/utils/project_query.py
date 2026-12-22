"""Project-only SQL tool. The model can propose a view, never a SQL fragment."""
from __future__ import annotations

import html
import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import date, timedelta

from utils.DB_vllm_32B import DB
from utils.project_access import policy, resolve_grants
from utils.sql_permissions import SQLAccessDenied, positive_id

logger = logging.getLogger(__name__)
_DENIED = "当前账号无权查询该范围或字段，或请求超出演示范围。"
_INVALID = "无法确定受支持的查询范围，请明确项目和要查的字段。"
_OPERATORS = frozenset(("=", ">", ">=", "<", "<="))
_MAX_ROWS = 100


@dataclass(frozen=True)
class Query:
    sql: str
    params: tuple
    menu: int
    detail: bool
    limit: int


class MissingMenu(SQLAccessDenied):
    """Distinguish a verified role denial from a planner or database failure."""


def _check(condition, reason=_DENIED):
    if not condition:
        raise SQLAccessDenied(reason)


def compile_query(plan, grants, permissions, columns):
    """Build one closed projection. No model-provided SQL, identifiers or joins."""
    _check(type(plan) is dict and set(plan) <= {"view", "fields", "where", "limit", "order"})
    name = plan.get("view")
    view = policy()["views"].get(name) if isinstance(name, str) else None
    _check(view, _INVALID)
    # A menu must be granted directly. Its parent grants no implicit access.
    if view["menu"] not in grants.menus:
        raise MissingMenu("当前账号没有该项业务查询权限。")
    _check(not permissions.allow_all_projects or grants.all_projects_eligible)
    fields = view["fields"]
    selected = plan.get("fields")
    _check(type(selected) is list and 0 < len(selected) <= len(fields))
    _check(all(isinstance(f, str) and f in fields for f in selected))
    _check(len(set(selected)) == len(selected))
    # Without project-list access, a child report may use an exact project
    # locator but may not enumerate project labels. Allocation owns its labels.
    locator_only = 42 not in grants.menus and view["menu"] != 250
    labels = {"项目名称", "项目编号"}
    if locator_only:
        _check(labels.isdisjoint(selected))
    limit = plan.get("limit", _MAX_ROWS)
    _check(type(limit) is int and 1 <= limit <= _MAX_ROWS)
    clauses, values, equals = [], [], set()
    filters = plan.get("where", [])
    _check(type(filters) is list and len(filters) <= 12)
    for item in filters:
        _check(type(item) is list and len(item) == 3)
        key, op, value = item
        _check(isinstance(key, str) and key in fields)
        _check(isinstance(op, str) and op in _OPERATORS)
        _check((isinstance(value, str) and 0 < len(value.strip()) <= 160)
               or (type(value) is int and abs(value) < 10**18)
               or (type(value) is float and math.isfinite(value) and abs(value) < 10**18))
        if locator_only and key in labels:
            _check(op == "=" and isinstance(value, str))
        if op == "=":
            equals.add(key)
        if (key in view.get("datetime_fields", ()) and isinstance(value, str)
                and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)):
            try:
                day = date.fromisoformat(value)
                start = day.isoformat() + " 00:00:00"
                end = ((day + timedelta(days=1)).isoformat() + " 00:00:00"
                       if op in ("=", ">", "<=") else None)
            except (ValueError, OverflowError) as exc:
                raise SQLAccessDenied("日期条件无效") from exc
            if op == "=":
                clauses.extend((f"`{key}` >= %s", f"`{key}` < %s"))
                values.extend((start, end))
            else:
                operator, boundary = {">": (">=", end), "<=": ("<", end)}.get(op, (op, start))
                clauses.append(f"`{key}` {operator} %s")
                values.append(boundary)
            continue
        clauses.append(f"`{key}` {op} %s")
        # Compare string identifiers as strings, never via MySQL numeric coercion.
        values.append(str(value))
    detail = bool(view.get("detail_keys"))
    if detail:
        _check(equals & {"项目名称", "项目编号"} and equals.intersection(view["detail_keys"]),
               "详情查询需要指定项目和一条记录的名称、证书号、标题或日期。")
    order = plan.get("order", [])
    _check(type(order) is list and len(order) in (0, 2))
    if order:
        _check(order[0] in selected and order[1] in ("ASC", "DESC"))
    # Only reviewed, server-owned expressions enter the inner SELECT. Reuse
    # SQLGlot to apply tenant and project filters to every source, including links.
    projection = ", ".join(f"{expr} AS `{key}`" for key, expr in fields.items())
    inner = permissions.restrict_sql(f"SELECT {projection} FROM {view['from']}", columns)
    sql = "SELECT " + ", ".join(f"`{key}`" for key in selected) + f" FROM ({inner}) AS scoped"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    if order:
        sql += f" ORDER BY `{order[0]}` {order[1]}"
    # Detect ambiguous detail queries even if the caller requested one record.
    sql += f" LIMIT {2 if detail else limit + 1}"
    return Query(sql, tuple(values), view["menu"], detail, limit)


def _plan(db, question):
    # The schema is static. No private sample values, SQL or grants in the prompt.
    catalog = {name: {"fields": list(v["fields"]), "detail_keys": v.get("detail_keys", []),
                      "datetime_fields": v.get("datetime_fields", [])}
               for name, v in policy()["views"].items()}
    instruction = """将问题完整对应到一个业务视图。只输出 JSON 对象。
格式 {"view":"视图名","fields":["要返回的字段"],"where":[["字段","=","值"]]}。
字段名和视图名必须逐字取自目录。where 条件按 AND 连接，操作符仅 =、>、>=、<、<=。
可选 order 为 ["已选字段","ASC"或"DESC"]，可选 limit 为 1 至 100 的整数。
保留问题中的全部条件，绝不编造项目、日期或人员。不指定条件则 where 为空列表。
日期使用 YYYY-MM-DD，预算月份使用 YYYY-MM。详情视图要求项目名称或编号和一个 detail_keys 字段精确匹配。
datetime_fields 是目录元数据，不可写入计划；其日期条件按整日比较，指定时刻使用 YYYY-MM-DD HH:MM:SS。
数值条件可以使用有限的整数或小数，不得使用布尔值、NaN 或无穷值。
工时表与分摊是不同业务。仅明确要求分摊时选择分摊。项目总预算和月度预算分开。
禁止把不支持的请求改写成相似问题。请求包含未列字段、跨视图、额外汇总、写操作或无法完整表达，返回 {}。
目录如下。\n"""
    response = db.client.chat.completions.create(
        model=db.model_name, temperature=0, max_tokens=512, extra_body=db.extra_body,
        response_format={"type": "json_object"},
        messages=[{"role": "system", "content": instruction + json.dumps(catalog, ensure_ascii=False)},
                  {"role": "user", "content": question}])
    return json.loads(response.choices[0].message.content)


def fetch_report(db, query):
    with db.conn.cursor() as cur:
        cur.execute(query.sql, query.params)
        headers = [col[0] for col in cur.description]
        rows = cur.fetchmany(query.limit + 1)
    _check(not query.detail or len(rows) <= 1, "匹配到多条详情，请指定唯一记录。")
    data = [dict(zip(headers, row)) for row in rows[:query.limit]]
    return {"project9": True, "status": "ok" if data else "empty",
            "fields": headers, "rowcount": len(data), "data": data,
            "truncated": len(rows) > query.limit, "menu": query.menu}


def denial(message, reason="outside_scope"):
    return {"project9": True, "status": "denied", "Access_check": False,
            "message": message, "reason": reason}


class ProjectDB(DB):
    """Instantiated only by the server-side project9 switch. Never use raw fallback."""

    def __init__(self, *args, authenticated_user_id=None, **kwargs):
        self.authenticated_user_id = positive_id(authenticated_user_id, "user_id")
        super().__init__(*args, **kwargs)

    def _load_project_access(self):
        # DB._initialize calls this hook on each new SQL tool invocation.
        self.grants = resolve_grants(
            self._read_internal, tenant_id=self.tenant_id, user_id=self.authenticated_user_id
        )
        # The staff binding is a separate data-scope guard. It cannot supply
        # user_id, change somebody's menu set or substitute for a missing login.
        self._verify_project_identity()
        self.permissions.allow_all_projects = (
            self.permissions.allow_all_projects and self.grants.all_projects_eligible
        )
        super()._load_project_access()

    def _verify_project_identity(self):
        staff_id = positive_id(self.staff_id, "staff_id")
        rows = self._read_internal(
            "SELECT 1 AS valid_binding FROM t_staff s "
            "JOIN t_tenant t ON t.ID=s.TENANT_ID "
            "WHERE s.TENANT_ID=%s AND s.ID=%s AND s.BELONG_USER_ID=%s "
            "AND s.OPERATER_STATUS>0 AND s.ENABLE_STATUS=9999 "
            "AND s.EXIST_WORK_STATUS=9999 AND s.LOCK_STATUS=7777 "
            "AND t.OPERATER_STATUS>0 AND t.ENABLE_STATUS=9999 AND t.VALID_STATUS=9999",
            (self.tenant_id, staff_id, self.authenticated_user_id),
        )
        _check(len(rows) == 1, "当前登录身份的项目范围无法确认。")

    def execute_sql(self, *args, **kwargs):
        return denial(_DENIED)

    def query_db(self, text_query):
        try:
            plan = _plan(self, text_query)
            _check(plan, _INVALID)
            # Recheck after model inference, including project membership.
            self._load_project_access()
            query = compile_query(plan, self.grants, self.permissions, self.table_columns)
            return fetch_report(self, query)
        except MissingMenu as exc:
            return denial(str(exc), "missing_menu")
        except SQLAccessDenied as exc:
            return denial(str(exc))
        except Exception as exc:
            logger.warning("project9 query unavailable (%s)", type(exc).__name__)
            return denial("本次权限校验或查询未完成，未返回数据。", "query_failed")


def render_report(result):
    """Publish only this tool result. Do not infer hidden fields from chat history."""
    if result.get("status") == "denied":
        return result["message"]
    if result.get("status") == "empty":
        return "当前授权范围内没有符合条件的记录。"
    if result.get("status") != "ok":
        return "查询未完成，未返回数据。"

    def cell(value):
        if value is None:
            return "—"
        text = html.escape(str(value)).replace("\n", " ").replace("\r", " ")
        return re.sub(r"([\\|`*_\[\]~])", r"\\\1", text)

    fields = result["fields"]
    lines = ["| " + " | ".join(fields) + " |", "|" + "---|" * len(fields)]
    lines.extend("| " + " | ".join(cell(row[key]) for key in fields) + " |"
                 for row in result["data"])
    if result.get("truncated"):
        lines.append(f"\n仅展示前 {len(result['data'])} 条记录。")
    return "\n".join(lines)
