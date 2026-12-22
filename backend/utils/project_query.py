"""Authorization for the normal SQL Agent. The model never selects its grants."""
from __future__ import annotations

import logging
from dataclasses import dataclass

from sqlglot import exp
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import Scope, traverse_scope

from utils.DB_vllm_32B import DB
from utils.project_access import policy, resolve_grants
from utils.sql_permissions import SQLAccessDenied, positive_id

logger = logging.getLogger(__name__)


class MenuDenied(SQLAccessDenied):
    def __init__(self, message="当前账号没有该项业务查询权限。", reason="missing_menu"):
        self.reason = reason
        super().__init__(message)


def denied(message, reason):
    return {"status": "denied", "project9": True, "Access_check": False,
            "reason": reason, "message": message}


def _required(ok, reason="field_denied"):
    if not ok:
        raise MenuDenied("本次查询包含未授权的字段或用途。", reason)


def _direct_condition(col, *, equality=False):
    """Only positive equality conjuncts count as exact locators."""
    node = col.parent
    if not isinstance(node, exp.EQ):
        return False
    other = node.expression if node.this is col else node.this
    if equality and not (isinstance(other, exp.Literal) and str(other.this).strip()):
        return False
    cursor = node.parent
    while isinstance(cursor, (exp.And, exp.Paren)):
        cursor = cursor.parent
    return isinstance(cursor, exp.Where) or (
        not equality and isinstance(cursor, exp.Join) and isinstance(other, exp.Column))


def _key_use(col):
    node = col.parent
    if isinstance(node, exp.Distinct):
        node = node.parent
    if isinstance(node, (exp.Count, exp.Group, exp.Ordered)):
        return True
    if isinstance(node, (exp.EQ, exp.In, exp.Is, exp.NullSafeEQ, exp.NEQ)):
        parent = node.parent
        while isinstance(parent, (exp.And, exp.Or, exp.Not, exp.Paren)):
            parent = parent.parent
        return isinstance(parent, (exp.Join, exp.Where))
    return False


def _source(scope, column):
    while scope is not None:
        src = scope.sources.get(column.table)
        if src is not None:
            return src
        scope = scope.parent
    raise MenuDenied("无法核验字段来源。", "unresolved")


def _detail_limit(name, rule, checked, perms):
    """Bind sensitive file details to a unique visible project record."""
    project = next(k for k, v in policy()["tables"].items() if v.get("locator"))
    labels = set(policy()["tables"][project]["locator"])
    _required(isinstance(checked, exp.Select) and len(list(checked.find_all(exp.Select))) == 1,
              "detail_scope")
    sources = {t.alias_or_name: t.name.lower() for t in checked.find_all(exp.Table)}
    project_tests, record_tests = [], []
    for col in checked.find_all(exp.Column):
        if not _direct_condition(col, equality=True):
            continue
        key, parent = col.name.upper(), col.parent
        value = parent.expression if parent.this is col else parent.this
        if not value.is_string:
            continue
        if sources.get(col.table) == project and key in labels:
            project_tests.append(exp.column(key, table="ap", quoted=True).eq(value.copy()))
        if sources.get(col.table) == name and key in rule["detail"]:
            record_tests.append(exp.column(key, table="ad", quoted=True).eq(value.copy()))
    _required(project_tests and record_tests, "detail_scope")
    conditions = project_tests + record_tests
    for alias in ("ap", "ad"):
        conditions.extend([exp.column("TENANT_ID", table=alias).eq(perms.tenant_id),
                           exp.column("OPERATER_STATUS", table=alias) > 0])
    if not perms.allow_all_projects:
        _required(perms.project_ids, "no_projects")
        conditions.append(exp.column("ID", table="ap").isin(*perms.project_ids))
    record = exp.column("ID", table="ad")
    target = (exp.select(exp.Min(this=record)).from_(exp.to_table(name).as_("ad"))
              .join(exp.to_table(project).as_("ap"), on=exp.column("PROJECT_ID", table="ad").eq(
                    exp.column("ID", table="ap"))).where(*conditions)
              .having(exp.Count(this=exp.Star()).eq(1)))
    return exp.column("ID", quoted=True).eq(target.subquery())


def _active_project(table_columns, perms):
    """All-project access still requires an existing project in this tenant."""
    _required("t_project" in perms.allowed_tables and
              {"ID", "TENANT_ID", "OPERATER_STATUS"} <= table_columns.get("t_project", set()))
    projects = (exp.select("ID").from_("t_project")
                .where(exp.column("TENANT_ID").eq(perms.tenant_id),
                       exp.column("OPERATER_STATUS") > 0))
    return exp.In(this=exp.column("PROJECT_ID", quoted=True), query=projects.subquery())


def _membership(rule, table_columns, perms, name):
    """Restrict shared dimensions and facts via their project member link."""
    link, foreign, local = rule["membership"]
    keys = table_columns.get(link, set())
    _required(link in perms.allowed_tables and
              {"PROJECT_ID", "TENANT_ID", "OPERATER_STATUS", foreign} <= keys)
    projected = [exp.column(foreign, quoted=True)]
    left = exp.column(local, quoted=True)
    if "PROJECT_ID" in table_columns[name]:
        projected.insert(0, exp.column("PROJECT_ID", quoted=True))
        left = exp.Tuple(expressions=[exp.column("PROJECT_ID", quoted=True), left])
    tests = [exp.column("TENANT_ID", quoted=True).eq(perms.tenant_id),
             exp.column("OPERATER_STATUS", quoted=True) > 0]
    if perms.allow_all_projects:
        tests.append(_active_project(table_columns, perms))
    else:
        _required(perms.project_ids, "no_projects")
        tests.append(exp.column("PROJECT_ID", quoted=True).isin(*perms.project_ids))
    q = exp.select(*projected).from_(exp.to_table(link)).where(*tests)
    return exp.In(this=left, query=q.subquery())


@dataclass(frozen=True)
class TableAccess:
    columns: frozenset
    row_filter: object = None
    calendar: dict | None = None

    def projection(self):
        # Named calendar components are derived exclusively from the
        # authorized date. Monthly grants cannot expose the stored day.
        date = self.calendar and self.calendar["source"]
        fields = []
        for key in sorted(self.columns):
            column = exp.column(key, quoted=True)
            if self.calendar and key in self.calendar["parts"]:
                component = {"YEAR": exp.Year, "MONTH": exp.Month, "DAY": exp.DayOfMonth}[
                    self.calendar["parts"][key]]
                column = component(this=exp.column(date, quoted=True)).as_(key, quoted=True)
            elif key == date and self.calendar["grain"] == "month":
                month = exp.Substring(this=column, start=exp.Literal.number(1),
                                      length=exp.Literal.number(7))
                column = exp.Concat(expressions=[month, exp.Literal.string("-01")]).as_(key, quoted=True)
            fields.append(column)
        return fields


class MenuGuard:
    """Compile a field policy per physical source, independent of query shape."""

    def __init__(self, grants, question):
        self.hidden_indexes = set()
        self.config = policy()
        self.menus = grants.menus
        self.active = set(self.menus)
        # An explicit business context can only narrow a grant set. It cannot
        # confer a menu. Absence of an allocation context excludes that use.
        for use in self.config["purposes"].values():
            if any(label in question for label in use["labels"]):
                self.active.intersection_update(use["menus"])
            else:
                self.active.difference_update(use["menus"])

    def hint(self):
        details = {name: r["detail"] for name, r in self.config["tables"].items() if r.get("detail")}
        return (self.identifiers() + " Use explicit columns. Internal keys are for joins, counts and conditions only. "
                "When retrieving file details use one SELECT and exact equality predicates on the "
                "project business identifier and one record locator. No fuzzy matching on these fields. "
                "Detail record locators: " + str(details))

    def identifiers(self):
        rules = self.config["tables"]
        names = {name: r["business_names"] for name, r in rules.items() if "business_names" in r}
        return ("Business identifiers (join the owning table to resolve them, never substitute "
                "internal primary or foreign keys): " + str(names)
                + ". Use them as exact filters only unless separately authorized for output.")

    def authorize(self, tree, tables, columns, perms):
        self.hidden_indexes.clear()
        self.generation_error = None
        rules = self.config["tables"]
        real = {t.name.lower() for t in tables}
        if not real <= rules.keys():
            raise MenuDenied()
        if not self.active:
            raise MenuDenied()
        for cte in tree.find_all(exp.CTE):
            _required(cte.alias_or_name.lower() not in rules, "source_conflict")
        for star in tree.find_all(exp.Star):
            _required(isinstance(star.parent, exp.Count), "wildcard")
        for join in tree.find_all(exp.Join):
            _required(not join.args.get("using") and not join.args.get("method"), "implicit_join")
        access, readable, locators = {}, {}, set()
        for name in real:
            rule = rules[name]
            matched = [v for k, v in rule["read"].items() if int(k) in self.active]
            if not matched:
                if not rule.get("locator") or len(real) == 1:
                    raise MenuDenied()
                locators.add(name)
            readable[name] = set().union(*matched)
            calendar = rule.get("calendar")
            if calendar and calendar["source"] in readable[name]:
                _required(calendar["source"] in columns.get(name, set()))
                readable[name].update(calendar["parts"])
            else:
                calendar = None
            permitted = (readable[name] | set(rule["keys"]) |
                         set(self.config["predicate_only"]) | set(rule.get("locator", [])))
            permitted &= columns.get(name, set())
            _required(permitted and {"TENANT_ID", "OPERATER_STATUS"} <= columns[name])
            predicate = None
            if "membership" in rule:
                predicate = _membership(rule, columns, perms, name)
            elif perms.allow_all_projects and "PROJECT_ID" in rule["keys"] and not rule.get("detail"):
                # Detail records already join the live project in _detail_limit.
                _required("PROJECT_ID" in columns[name])
                predicate = _active_project(columns, perms)
            access[name] = TableAccess(frozenset(permitted), predicate, calendar)

        # Resolve aliases, derived tables, CTEs, correlated columns and UNION
        # branches on a copy. Never use the optimizer's SQL for execution.
        schema = {n: {c: "UNKNOWN" for c in columns[n]} for n in real}
        copy = tree.copy()
        for c in copy.find_all(exp.Column):
            if isinstance(c.this, exp.Identifier):
                c.this.set("this", c.name.upper())
        for a in copy.find_all(exp.Alias):
            if a.alias:
                a.args["alias"].set("this", a.alias.upper())
        try:
            checked = qualify(copy, dialect="mysql", schema=schema, infer_schema=False,
                              expand_stars=False, validate_qualify_columns=True)
            scopes = traverse_scope(checked)
        except Exception as exc:
            raise MenuDenied("无法核验字段来源。", "unresolved") from exc
        seen = set()
        needed_locators, exact_locators = set(), set()
        hidden_sources = set()
        for scope in scopes:
            for _, src in scope.selected_sources.values():
                if isinstance(src, exp.Table):
                    seen.add(src.name.lower())
                    if src.name.lower() in locators:
                        needed_locators.add(id(src))
            for col in scope.columns:
                source = _source(scope, col)
                key = col.name.upper()
                if isinstance(source, Scope):
                    if (id(source), key) not in hidden_sources:
                        continue
                    internal = True
                else:
                    _required(isinstance(source, exp.Table))
                    name = source.name.lower()
                    _required(name in access and key in access[name].columns)
                    if key in readable[name]:
                        continue
                    if name in locators and key in rules[name]["locator"]:
                        _required(_direct_condition(col, equality=True), "missing_menu")
                        exact_locators.add(id(source))
                        continue
                    internal = key in rules[name]["keys"]
                if internal:
                    if isinstance(col.parent, exp.EQ):
                        other = col.parent.expression if col.parent.this is col else col.parent.this
                        if isinstance(other, exp.Literal) and other.is_string and not other.this.isdigit():
                            self.generation_error = ("Internal numeric key compared with a business label. "
                                                     + self.identifiers())
                    if not _key_use(col):
                        # The agent adds identity columns for disambiguation.
                        # Keep their SQL semantics, remove them at the cursor
                        # boundary before creating facts, rows or tool output.
                        item = col.parent if isinstance(col.parent, exp.Alias) else col
                        if item.parent is scope.expression and scope.expression is not checked:
                            _required(isinstance(scope.expression, exp.Select) and
                                      (scope.is_cte or scope.is_derived_table) and
                                      isinstance(scope.parent.expression, exp.Select) and
                                      not scope.outer_columns, "key_only")
                            hidden_sources.add((id(scope), item.alias_or_name.upper()))
                            continue
                        _required(isinstance(checked, exp.Select) and item.parent is checked,
                                  "key_only")
                        positions = [i for i, x in enumerate(checked.expressions) if x is item]
                        _required(positions, "key_only")
                        self.hidden_indexes.update(positions)
                        if item.alias and any(item.alias in r.get("business_names", {})
                                              for r in rules.values()):
                            self.generation_error = ("Do not alias an internal key as a business field. "
                                                     + self.identifiers())
                else:
                    parent = col.parent
                    _required(isinstance(parent, (exp.EQ, exp.GT, exp.GTE, exp.NEQ, exp.In))
                              and isinstance(parent.parent, (exp.And, exp.Where, exp.Join)))
        _required(seen == real, "unresolved")
        _required(needed_locators <= exact_locators, "missing_menu")
        if self.hidden_indexes:
            _required(len(self.hidden_indexes) < len(checked.expressions), "key_only")
        for name in real:
            if rules[name].get("detail"):
                access[name] = TableAccess(access[name].columns, _detail_limit(
                    name, rules[name], checked, perms))
        return access


class ProjectDB(DB):
    """Use DB.query_db, its SQL retries and the original typed answer path."""

    def __init__(self, *args, authenticated_user_id=None, **kwargs):
        self.authenticated_user_id = positive_id(authenticated_user_id, "user_id")
        self._session_admin = kwargs.get("allow_all_projects") is True
        self._question = ""
        super().__init__(*args, **kwargs)

    def _load_project_access(self):
        grants = resolve_grants(self._read_internal, tenant_id=self.tenant_id,
                                user_id=self.authenticated_user_id)
        self._verify_project_identity()
        self.permissions.allow_all_projects = self._session_admin and grants.all_projects_eligible
        self.permissions.project_ids = ()
        self.permissions.project_names = ()
        super()._load_project_access()
        self.permissions.menu_guard = MenuGuard(grants, self._question)
        if not self.permissions.allow_all_projects and not self.permissions.project_ids:
            raise SQLAccessDenied("当前员工无可访问项目")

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
        if len(rows) != 1:
            raise SQLAccessDenied("当前登录身份的项目范围无法确认。")

    def get_database_comments(self):
        return super().get_database_comments() + "\n" + self.permissions.menu_guard.identifiers()

    def _database_value_hints(self, table_names, question):
        # No raw sample values before the compiled SQL has passed its checks.
        return "N/A"

    def query_db(self, text_query):
        self._question = text_query
        return super().query_db(text_query)

    def execute_sql(self, sql, **kwargs):
        try:
            self._load_project_access()
        except SQLAccessDenied:
            return denied("当前登录身份或授权已变更，请重新确认权限。", "identity")
        except Exception as exc:
            logger.warning("Cannot reload project permissions (%s)", type(exc).__name__)
            return denied("查询授权暂时无法核验。", "unavailable")
        result = super().execute_sql(sql, **kwargs)
        # Filter predicates contain the server's list of visible project IDs.
        # They are not answer evidence and must not leave the SQL layer.
        if result.pop("executed_sql", None) is not None:
            result["query_executed"] = True
        if result.get("status") == "denied" and not result.get("project9"):
            return denied(result.get("message", "未获得查询授权。"), "policy")
        return result


def render_report(result):
    return result.get("message") or "本次查询未获得授权。"
