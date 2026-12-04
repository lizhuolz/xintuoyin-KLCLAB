from __future__ import annotations
import ast
import json
from typing import Literal
from langchain_core.messages import AIMessage, HumanMessage
from agent.messagestate import GraphState
from langchain_core.messages import ToolMessage


def route_start(state: GraphState) -> Literal["should_sql", "chatbot_web"]:
    return "chatbot_web" if state.get("enable_web") else "should_sql"


def route_after_should_sql(state: GraphState) -> Literal["sql_planner", "chatbot_local", "end"]:
    if state["sql_needed"]:
        return "sql_planner"
    # In web mode the requested search has already completed.
    return "end" if state.get("enable_web") else "chatbot_local"


# =============================
# 6) 路由：sql_planner 是否产生 tool_calls？
# =============================
def route_after_sql_planner(state: GraphState) -> Literal["sql_tools", "sql_answer"]:
    last = state["messages"][-1]
    if isinstance(last, AIMessage) and getattr(last, "tool_calls", None):
        return "sql_tools"
    return "sql_answer"


# =============================
# SQL 工具结果决定是否进入知识库回退
# =============================
_SQL_FAIL_INDICATORS = ("error", "错误", "未找到", "no result", "empty", "不存在", "no data")


def _sql_content_failed(content) -> bool:
    if not isinstance(content, str):
        return False
    result = None
    for parser in (json.loads, ast.literal_eval):
        try:
            result = parser(content)
            break
        except (ValueError, SyntaxError, TypeError):
            continue
    if isinstance(result, dict):
        if result.get("status") == "denied" or result.get("Access_check") is False:
            return False
        if "status" in result:
            return result["status"] == "error"
        if "data" in result:
            return not isinstance(result["data"], list)
        return "error" in result
    return any(word in content.lower() for word in _SQL_FAIL_INDICATORS)


def _last_tool_msg_failed_for(messages, tool_name: str) -> bool:
    """从后往前找最后一个该工具的 ToolMessage，判断它是否执行失败。"""
    for msg in reversed(messages):
        if isinstance(msg, ToolMessage) and (msg.name or "") == tool_name:
            return _sql_content_failed(msg.content or "")
    return False


def route_after_chatbot_local(state: GraphState) -> Literal["tools_local", "end"]:
    last = state["messages"][-1]
    if isinstance(last, AIMessage) and last.tool_calls:
        return "tools_local"
    return "end"


def route_after_chatbot_web(state: GraphState) -> Literal["tools_web", "should_sql"]:
    last = state["messages"][-1]
    if isinstance(last, AIMessage) and last.tool_calls:
        return "tools_web"
    return "should_sql"


def route_after_sql_answer(state: GraphState) -> Literal["sql_rag_fallback", "end"]:
    """SQL 回答后检查是否需要回退到 RAG。"""
    if state.get("sql_fallback_done"):
        return "end"
    if _last_tool_msg_failed_for(state["messages"], "sql_tool"):
        return "sql_rag_fallback"
    return "end"


def sql_rag_fallback_node(state: GraphState):
    """SQL 查询无结果时，清理 SQL 相关消息，提示模型用 rag_tool 重试。"""
    messages = list(state["messages"])
    # 移除 SQL 子流程产生的消息（ToolMessage + 相关 AIMessage）
    cleaned = []
    skip_tool_ids = set()
    for msg in messages:
        if isinstance(msg, ToolMessage) and (msg.name or "") == "sql_tool":
            skip_tool_ids.add(getattr(msg, "tool_call_id", None))
            continue
        if isinstance(msg, AIMessage):
            tool_calls = getattr(msg, "tool_calls", None) or []
            if any(tc.get("name") == "sql_tool" for tc in tool_calls):
                continue
        cleaned.append(msg)
    # 添加提示
    cleaned.append(HumanMessage(
        content="数据库中未查询到相关数据，请尝试调用 rag_tool 从知识库中检索回答。"
    ))
    return {"messages": cleaned, "sql_fallback_done": True}
