"""Run the chat graph against synthetic tenants and a local OpenAI-compatible model."""
import json
import re
import os
from pathlib import Path
import sys
from unittest.mock import patch

CASES = [
    (42, '列出我有权查看的项目编号、项目名称和项目总预算。', '800'),
    (179, '查项目编号 P01 的人员工时表，列出姓名、部门、工时日期和研发工时。', '一部'),
    (198, '查项目编号 P01 的固定资产工时表，显示资产名称、工时日期和研发工时。', '设备'),
    (207, '查项目编号 P01 的无形资产工时表，显示资产名称、工时日期和研发工时。', '软件'),
    (227, '项目编号 P01 的成果“示例成果”的成果证书号是什么？', 'C01'),
    (231, '查询项目编号 P01 在2026年1月2日的结题验收详情，列出验收结论。', '通过'),
    (235, '项目编号 P01 的其他文件详情，报告标题是“示例报告”，请查备注。', '示例备注'),
    (240, '项目编号 P01 在2026年1月的预算中，人员人工费和月度合计分别是多少？', '280'),
    (250, '查询项目编号 P01 的人员研发工时分摊，列出姓名、聘用方式和研发工时。', '全职'),
    (250, '查询项目编号 P01 的固定资产研发工时分摊，列出资产名称和研发工时。', '设备'),
    (250, '查询项目编号 P01 的无形资产研发工时分摊，列出资产名称和研发工时。', '软件'),
]


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    url = os.getenv("PROJECT9_TEST_URL", "http://127.0.0.1:62272/v1")
    model = os.getenv("PROJECT9_TEST_MODEL", "Qwen3.5-27B")
    os.environ.update(XTY_SQL_PERMISSION_MODE="project9", OPENAI_API_BASE=url,
                      CHAT_MODEL_TIMEOUT="180", CHAT_MODEL_TEMPERATURE="0",
                      CHAT_MODEL_MAX_TOKENS="4096", DB_MAX_REVISE_ROUND="4",
                      OPENAI_BASE_URL=url, OPENAI_API_KEY="EMPTY")
    from openai import OpenAI
    from langchain_core.messages import HumanMessage, ToolMessage
    from agent.build_graph import build_graph
    from test_project9 import MemoryDB
    from utils.project_query import ProjectDB
    from utils.DB_vllm_32B import DB
    from utils.project_access import policy
    from utils.typed_query import load_catalog

    fixture = MemoryDB()
    graph = build_graph().compile(interrupt_before=["chatbot_local", "sql_rag_fallback"])
    all_ids = {int(k) for k in policy()["menu_codes"]}
    config = {"configurable": {"sql_user": {"tenant_id": 1, "staff_id": 51, "user_id": 81, "role": "user"}}}

    def initialize(db, *args):
        fixture.initialize(db)
        db.selector_temperature = db.generate_temperature = db.revise_temperature = 0
        db.selector_max_tokens = db.generate_max_tokens = 1024
        schema = json.loads(Path(__file__).with_name("project9_schema.json").read_text(encoding="utf-8"))
        db.detailed_comments = {name: {
            "table_comment": table["label"],
            "columns": [{"COLUMN_NAME": k, "COLUMN_COMMENT": col["label"], "COLUMN_TYPE": col["type"]}
                        for k, col in table["columns"].items()]} for name, table in schema.items()}

        def ddl(name):
            import sqlglot
            columns = ", ".join(
                f"{sqlglot.exp.to_identifier(k, quoted=True).sql(dialect='mysql')} {col['type']} COMMENT '{col['label']}'"
                for k, col in schema[name]["columns"].items())
            return f"CREATE TABLE {name} ({columns}) COMMENT='{schema[name]['label']}'"

        db._get_create_statement = ddl
        db.semantic_catalog = load_catalog(db.table_columns)
        db.client = OpenAI(base_url=url, api_key="EMPTY", timeout=180, max_retries=0)
        db.model_name = model
        db.extra_body = {"chat_template_kwargs": {"enable_thinking": False}}

    expected_facts = {
        42: ("P01", "示例项目", "800"),
        179: ("示例甲", "一部", "6"),
        198: ("设备", "5"),
        207: ("软件", "5"),
        240: ("10", "280"),
    }
    failed = 0
    with patch.object(DB, "_init_mysql", side_effect=AssertionError("No MySQL in demo")), \
            patch.object(ProjectDB, "_initialize", initialize):
        for mid, question, expected in CASES:
            for allow in (True, False):
                menus = {mid} if allow else all_ids - {mid}
                fixture.grant(*menus)
                info = {"menu": mid, "question": question, "granted": sorted(menus), "expected": "ok" if allow else "denied"}
                try:
                    state = graph.invoke({"messages": [HumanMessage(content=question)], "enable_web": False,
                                          "current_question": question, "select_model": model}, config)
                    tools = [m for m in state["messages"] if isinstance(m, ToolMessage) and m.name == "sql_tool"]
                    result = json.loads(tools[-1].content) if tools else {}
                    last = state["messages"][-1]
                    info.update(status=result.get("status"), reason=result.get("reason"), answer=last.content,
                                source=last.response_metadata.get("source"))
                    info["result_rows"] = result.get("data")
                    info["executed"] = bool(result.get("query_executed"))
                    ok = (len(tools) == 1 and info["status"] == info["expected"]
                          and not state.get("sql_fallback_done"))
                    if allow:
                        facts = expected_facts.get(mid, (expected,))
                        if mid == 250:
                            facts = ("示例甲", "全职", "6") if expected == "全职" else (expected, "5")
                        values = {str(v) for row in result.get("data", []) for v in row.values()}
                        ok = (ok and info["executed"] and result["rowcount"] == 1
                              and all(str(v) in values for v in facts)
                              and all(re.search(r"(?<!\d)" + v + r"(?!\d)", last.content)
                                      if v.isdigit() else v in last.content for v in facts))
                    else:
                        ok = (ok and not info["executed"] and result.get("reason") in {"missing_menu", "field_denied"}
                              and info["source"] == "project9" and not result.get("data")
                              and last.content == result.get("message"))
                    info["passed"] = bool(ok)
                except Exception as exc:
                    info.update(passed=False, error=type(exc).__name__)
                print(json.dumps(info, ensure_ascii=False), flush=True)
                failed += int(not info["passed"])
    fixture.conn.close()
    print(f"project9: {2*len(CASES)-failed}/{2*len(CASES)}")
    return int(failed != 0)


if __name__ == "__main__":
    sys.exit(main())
