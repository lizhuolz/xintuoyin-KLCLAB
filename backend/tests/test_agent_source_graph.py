"""Exercise the actual graph wiring with offline models and real tool dispatch."""
import ast
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.graph import END, START, StateGraph
from langgraph.prebuilt import ToolNode

from agent.messagestate import GraphState
from agent.node import make_should_sql_node
from agent import router
from agent.sql_planner import make_sql_planner_node
from test_sql_flow_integration import production_prompt


BACKEND = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    'source_graph_sql_operator', BACKEND / 'agent/tools/db_operator.py')
operator = importlib.util.module_from_spec(spec)
spec.loader.exec_module(operator)


class AgentSourceGraphTests(unittest.TestCase):
    def run_graph(self, *, needed=True, web=False, result=None, use_rag=False,
                  question='这个项目还在推进吗？', decision=None):
        """Load build_graph itself without starting application services."""
        if result is None:
            result = {'status': 'ok', 'data': [{'状态': '推进中'}]}
        requests = []
        classifications = []
        user = {'tenant_id': 6, 'staff_id': 51, 'role': 'user'}
        context = '项目ID 17；附件普通编号0006；仅作为本次请求的背景。'
        database = SimpleNamespace(query_context='', close=Mock())

        def query_db(*, text_query):
            requests.append(('sql', text_query, database.query_context))
            return result

        database.query_db = query_db

        @tool('rag_tool')
        def rag_tool(question: str) -> str:
            """Retrieve offline authorized knowledge for the original question."""
            requests.append(('rag', question))
            return '知识库原文：本项目正在推进。'

        @tool('tavily_search_with_summary')
        def search_tool(question: str) -> str:
            """Return an offline search response without external access."""
            requests.append(('web', question))
            return '{"results": []}'

        def has_result(state, name):
            return any(isinstance(message, ToolMessage) and message.name == name
                       for message in state['messages'])

        def chatbot_local(state):
            if (use_rag or state.get('sql_fallback_done')) and not has_result(state, 'rag_tool'):
                return {'messages': [AIMessage(content='', tool_calls=[{
                    'name': 'rag_tool', 'args': {'question': state['current_question']}, 'id': 'rag'}])]}
            return {'messages': [AIMessage(content='知识库答复' if use_rag or state.get('sql_fallback_done') else '普通答复')]}

        def chatbot_web(state):
            if not has_result(state, 'tavily_search_with_summary'):
                return {'messages': [AIMessage(content='', tool_calls=[{
                    'name': 'tavily_search_with_summary',
                    'args': {'question': state['current_question']}, 'id': 'search'}])]}
            return {'messages': [AIMessage(content='网页答复')]}

        real_classifier = make_should_sql_node('sql_tool')

        def classifier(state):
            classifications.append(state['current_question'])
            return real_classifier(state)

        def sql_answer(state):
            return {'messages': [AIMessage(content='数据库结果状态：' + result['status'])]}

        namespace = dict(StateGraph=StateGraph, GraphState=GraphState, START=START, END=END,
                         local_chatbot_node=chatbot_local, web_chatbot_node=chatbot_web,
                         local_tools_node=ToolNode([rag_tool]), web_tools_node=ToolNode([search_tool]),
                         should_sql_node=classifier, sql_planner_node=make_sql_planner_node(),
                         sql_tools_node=ToolNode([operator.sql_tool]), sql_answer_node=sql_answer)
        for name in ('route_start', 'route_after_chatbot_local', 'route_after_chatbot_web',
                     'route_after_should_sql', 'route_after_sql_planner', 'route_after_sql_answer',
                     'sql_rag_fallback_node'):
            namespace[name] = getattr(router, name)
        tree = ast.parse((BACKEND / 'agent/build_graph.py').read_text())
        build = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'build_graph')
        exec(compile(ast.Module(body=[build], type_ignores=[]), str(BACKEND / 'agent/build_graph.py'), 'exec'), namespace)
        graph = namespace['build_graph']().compile()
        judge = Mock()
        judge.invoke.return_value = AIMessage(content=decision if decision is not None else
                                             json.dumps({'sql_needed': needed, 'reason': '离线数据来源判定'}))
        inputs = {'messages': [HumanMessage(content=production_prompt(question))],
                  'current_question': question, 'query_context': context,
                  'select_model': 'offline', 'enable_web': web}
        config = {'configurable': {'sql_user': dict(user), 'sql_query_context': context}}
        # The tool must use the server snapshot even when the executing thread
        # has no request-local authenticated identity available.
        current_user = Mock(side_effect=AssertionError('SQL lost the request identity snapshot'))
        with patch('langchain_openai.ChatOpenAI', return_value=judge), \
             patch.object(operator, 'get_db_instance', return_value=database) as factory, \
             patch.dict('sys.modules', {'services.user_auth': SimpleNamespace(get_current_user=current_user)}):
            try:
                events = list(graph.stream(inputs, config=config, stream_mode=['updates', 'values']))
            except ValueError:
                self.assertEqual(classifications, [question])
                self.assertEqual(requests, [])
                factory.assert_not_called()
                current_user.assert_not_called()
                raise
        visited = [name for mode, update in events if mode == 'updates' for name in update]
        final = [value for mode, value in events if mode == 'values'][-1]
        self.assertEqual(classifications, [question])
        self.assertEqual(judge.invoke.call_args.args[0][-1].content, '用户问题：' + question)
        self.assertEqual(final['current_question'], question)
        self.assertEqual(final['query_context'], context)
        current_user.assert_not_called()
        if any(request[0] == 'sql' for request in requests):
            factory.assert_called_once_with(user)
            self.assertEqual(requests[[request[0] for request in requests].index('sql')],
                             ('sql', question, context))
            database.close.assert_called_once_with()
        else:
            factory.assert_not_called()
        return visited, requests, final

    def test_local_sql_classifies_before_chat_and_keeps_exact_question_and_identity(self):
        visited, requests, _ = self.run_graph()
        self.assertEqual(visited, ['should_sql', 'sql_planner', 'sql_tools', 'sql_answer'])
        self.assertEqual([request[0] for request in requests], ['sql'])

    def test_ordinary_local_chat_runs_after_one_classification(self):
        visited, requests, final = self.run_graph(needed=False, question='解释一下项目管理。')
        self.assertEqual(visited, ['should_sql', 'chatbot_local'])
        self.assertEqual(requests, [])
        self.assertEqual(final['messages'][-1].content, '普通答复')

    def test_local_knowledge_tool_does_not_reclassify_after_its_result(self):
        visited, requests, _ = self.run_graph(needed=False, use_rag=True)
        self.assertEqual(visited, ['should_sql', 'chatbot_local', 'tools_local', 'chatbot_local'])
        self.assertEqual([request[0] for request in requests], ['rag'])

    def test_explicit_web_search_precedes_classification_for_both_decisions(self):
        for needed in (False, True):
            with self.subTest(needed=needed):
                visited, requests, _ = self.run_graph(web=True, needed=needed)
                expected = ['chatbot_web', 'tools_web', 'chatbot_web', 'should_sql']
                if needed:
                    expected += ['sql_planner', 'sql_tools', 'sql_answer']
                self.assertEqual(visited, expected)
                self.assertEqual([request[0] for request in requests], ['web', 'sql'] if needed else ['web'])

    def test_execution_error_uses_existing_rag_fallback_once_with_original_question(self):
        question = '该项目成员本月登记了多少工时？'
        visited, requests, final = self.run_graph(result={'status': 'error', 'message': '离线查询失败'},
                                                 question=question)
        self.assertEqual(visited, ['should_sql', 'sql_planner', 'sql_tools', 'sql_answer',
                                   'sql_rag_fallback', 'chatbot_local', 'tools_local', 'chatbot_local'])
        self.assertEqual([request[0] for request in requests], ['sql', 'rag'])
        self.assertEqual(requests[-1], ('rag', question))
        self.assertTrue(final['sql_fallback_done'])

    def test_empty_and_denied_results_end_without_knowledge_fallback(self):
        for result in ({'status': 'empty', 'data': []},
                       {'status': 'denied', 'Access_check': False}):
            with self.subTest(status=result['status']):
                visited, requests, final = self.run_graph(result=result)
                self.assertEqual(visited, ['should_sql', 'sql_planner', 'sql_tools', 'sql_answer'])
                self.assertEqual([request[0] for request in requests], ['sql'])
                self.assertFalse(final.get('sql_fallback_done'))

    def test_invalid_classifier_decision_stops_before_chat_or_database(self):
        for decision in ('{"sql_needed":"false"}', '{}', 'broken'):
            with self.subTest(decision=decision), self.assertRaises(ValueError):
                self.run_graph(decision=decision)


if __name__ == '__main__':
    unittest.main()
