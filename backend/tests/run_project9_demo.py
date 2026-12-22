"""Run the chat graph against synthetic tenants and a local OpenAI-compatible model."""
import json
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
                      OPENAI_BASE_URL=url, OPENAI_API_KEY="EMPTY")
    from openai import OpenAI
    from langchain_core.messages import HumanMessage, ToolMessage
    from agent.build_graph import build_graph
    from test_project9 import MemoryDB
    from utils.project_query import ProjectDB
    from utils.DB_vllm_32B import DB
    from utils.project_access import policy

    fixture = MemoryDB()
    graph = build_graph().compile(interrupt_before=["chatbot_local", "sql_rag_fallback"])
    all_ids = {int(k) for k in policy()["menu_codes"]}
    config = {"configurable": {"sql_user": {"tenant_id": 1, "staff_id": 51, "user_id": 81, "role": "user"}}}

    def initialize(db, *args):
        fixture.initialize(db)
        db.client = OpenAI(base_url=url, api_key="EMPTY", timeout=60, max_retries=0)
        db.model_name = model
        db.extra_body = {"chat_template_kwargs": {"enable_thinking": False}}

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
                    ok = (len(tools) == 1 and info["source"] == "project9" and info["status"] == info["expected"]
                          and not state.get("sql_fallback_done"))
                    if allow:
                        ok = ok and result.get("menu") == mid and expected in last.content and result["rowcount"] == 1
                    else:
                        ok = (ok and result.get("reason") == "missing_menu" and not result.get("data")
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
