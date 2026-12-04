import unittest
from unittest.mock import Mock, patch

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent.node import make_should_sql_node
from agent.router import (
    route_after_chatbot_local, route_after_chatbot_web, route_after_should_sql,
    route_after_sql_answer, route_start,
)


class ChatSourceRouteTests(unittest.TestCase):
    def test_explicit_web_mode_runs_search_then_classifies_once(self):
        state = {"enable_web": True}
        self.assertEqual(route_start(state), "chatbot_web")
        state["messages"] = [AIMessage(content="", tool_calls=[
            {"name": "search", "args": {}, "id": "s"}
        ])]
        self.assertEqual(route_after_chatbot_web(state), "tools_web")
        state["messages"].append(AIMessage(content="网页回答"))
        self.assertEqual(route_after_chatbot_web(state), "should_sql")
        self.assertEqual(route_after_should_sql(dict(state, sql_needed=False)), "end")
        self.assertEqual(route_after_should_sql(dict(state, sql_needed=True)), "sql_planner")

    def test_knowledge_tool_and_sql_fallback_can_finish_without_reclassification(self):
        call = AIMessage(content="", tool_calls=[{"name": "rag_tool", "args": {}, "id": "r"}])
        self.assertEqual(route_after_chatbot_local({"messages": [call]}), "tools_local")
        for payload, expected in [('{"status":"error"}', "sql_rag_fallback"),
                                  ('{"status":"denied"}', "end"), ('{"status":"ok","data":[]}', "end")]:
            with self.subTest(payload=payload):
                result = ToolMessage(content=payload, name="sql_tool", tool_call_id="q")
                self.assertEqual(route_after_sql_answer({"messages": [result]}), expected)
        self.assertEqual(route_after_chatbot_local({"sql_fallback_done": True,
                                                  "messages": [AIMessage(content="资料说明")]}), "end")

    def test_malformed_decision_surfaces_as_error(self):
        state = {"messages": [HumanMessage(content="当前进度如何？")], "select_model": "offline"}
        for response in ['{"sql_needed":"false"}', '{}', 'broken']:
            with self.subTest(response=response):
                model = Mock()
                model.invoke.return_value = AIMessage(content=response)
                with patch("langchain_openai.ChatOpenAI", return_value=model):
                    with self.assertRaises(ValueError):
                        make_should_sql_node("sql_tool")(state)
