"""SOLO Chat Completions delivers deltas before the upstream completes."""
import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import trae_proxy as proxy


class SoloStreamingTest(unittest.TestCase):
    def test_tool_arguments_are_validated_before_release(self):
        lines = [
            b'data: {"tool_calls":[{"index":0,"id":"call_1","function_call":{"name":"read","arguments":"{\\"path\\":"}}]}\n',
            b'data: {"tool_calls":[{"index":0,"function_call":{"arguments":"\\"x\\"}"}}]}\n',
            b'data: {"finish_reason":"tool_calls"}\n',
            b'data: [DONE]\n',
        ]
        parts = list(proxy._solo_deltas(lines))
        call = parts[0][0]['tool_calls'][0]
        self.assertEqual(json.loads(call['function']['arguments']), {'path': 'x'})
        self.assertEqual(parts[-1][1], 'tool_calls')

    def test_truncated_stream_does_not_report_success(self):
        with self.assertRaises(proxy.UpstreamStatus):
            list(proxy._solo_deltas([b'data: {"response":"partial"}\n']))

    def test_reasoning_and_text_are_delivered_incrementally(self):
        release = threading.Event()
        closed = threading.Event()

        class Upstream:
            def __iter__(self):
                yield b'data: {"reasoning_content":"thinking"}\n'
                if not release.wait(5):
                    raise RuntimeError('client did not receive the first delta')
                yield b'data: {"response":"done"}\n'
                yield b'data: {"finish_reason":"stop","prompt_tokens":2,"completion_tokens":1,"total_tokens":3}\n'
                yield b'data: [DONE]\n'

            def close(self):
                closed.set()

        account = SimpleNamespace(uid='fixture')
        pool = SimpleNamespace(pick=lambda **kw: account)
        handler = proxy.Handler
        with patch.object(proxy, 'POOL', pool), \
             patch.object(handler, '_model_precheck', return_value=None), \
             patch.object(handler, '_effective_realm', return_value='cn'), \
             patch.object(handler, '_key_id_for_usage', return_value=None), \
             patch.object(proxy, 'enforce_model_context'), \
             patch.object(proxy.trae_accounts, 'ensure_personal_account'), \
             patch.object(proxy, '_open_solo_chat', return_value=Upstream()), \
             patch.object(proxy, 'record_usage') as usage:
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                payload = {'model': 'minimax-m3', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True}
                conn.request('POST', '/v1/chat/completions', json.dumps(payload), {'Content-Type': 'application/json'})
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                first = response.readline().decode()
                self.assertIn('thinking', first)
                release.set()
                rest = response.read().decode()
                self.assertIn('done', rest)
                self.assertIn('[DONE]', rest)
                self.assertTrue(closed.wait(2))
                usage.assert_called_once()
                conn.close()
            finally:
                release.set()
                server.shutdown()
                server.server_close()
                thread.join()


if __name__ == '__main__':
    unittest.main()
