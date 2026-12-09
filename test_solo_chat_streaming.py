"""SOLO Chat Completions delivers deltas before the upstream completes."""
import http.client
import json
import socket
import threading
import unittest
from http.server import ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch

import trae_proxy as proxy


class SoloStreamingTest(unittest.TestCase):
    def test_client_disconnect_closes_upstream_during_idle(self):
        waiting = threading.Event()
        closed = threading.Event()

        class Upstream:
            def __iter__(self):
                yield b'data: {"response":"first"}\n'
                waiting.set()
                closed.wait(5)

            def close(self):
                closed.set()

        handler = proxy.Handler
        with patch.object(proxy, 'POOL', SimpleNamespace(pick=lambda **kw: SimpleNamespace(uid='fixture'))), \
             patch.object(handler, '_model_precheck', return_value=None), \
             patch.object(handler, '_effective_realm', return_value='cn'), \
             patch.object(handler, '_key_id_for_usage', return_value=None), \
             patch.object(proxy, 'enforce_model_context'), \
             patch.object(proxy.trae_accounts, 'ensure_personal_account'), \
             patch.object(proxy, '_open_solo_chat', return_value=Upstream()), \
             patch.object(proxy, 'record_usage') as usage, \
             patch.dict('os.environ', {'QD_SSE_HEARTBEAT': '0.05'}):
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            conn = None
            try:
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                payload = {'model': 'minimax-m3', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True}
                conn.request('POST', '/v1/chat/completions', json.dumps(payload), {'Content-Type': 'application/json'})
                response = conn.getresponse()
                self.assertIn(b'first', response.readline())
                self.assertTrue(waiting.wait(2))
                conn.sock.shutdown(socket.SHUT_RDWR)
                conn.close()
                self.assertTrue(closed.wait(3))
                usage.assert_not_called()
            finally:
                if conn:
                    conn.close()
                closed.set()
                server.shutdown()
                server.server_close()
                thread.join()

    def test_stream_heartbeat_while_upstream_is_idle(self):
        release = threading.Event()
        closed = threading.Event()

        class Upstream:
            def __iter__(self):
                yield b'data: {"response":"first"}\n'
                if not release.wait(5):
                    raise RuntimeError('client did not receive heartbeat')
                yield b'data: {"response":"second"}\n'
                yield b'data: [DONE]\n'

            def close(self):
                closed.set()

        handler = proxy.Handler
        with patch.object(proxy, 'POOL', SimpleNamespace(pick=lambda **kw: SimpleNamespace(uid='fixture'))), \
             patch.object(handler, '_model_precheck', return_value=None), \
             patch.object(handler, '_effective_realm', return_value='cn'), \
             patch.object(handler, '_key_id_for_usage', return_value=None), \
             patch.object(proxy, 'enforce_model_context'), \
             patch.object(proxy.trae_accounts, 'ensure_personal_account'), \
             patch.object(proxy, '_open_solo_chat', return_value=Upstream()), \
             patch.object(proxy, 'record_usage'), \
             patch.dict('os.environ', {'QD_SSE_HEARTBEAT': '0.05'}):
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                payload = {'model': 'minimax-m3', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True}
                conn.request('POST', '/v1/chat/completions', json.dumps(payload), {'Content-Type': 'application/json'})
                response = conn.getresponse()
                self.assertIn(b'first', response.readline())
                self.assertEqual(response.readline(), b'\n')
                self.assertEqual(response.readline(), b': ping\n')
                release.set()
                rest = response.read()
                self.assertIn(b'second', rest)
                self.assertIn(b'[DONE]', rest)
                self.assertTrue(closed.wait(2))
                conn.close()
            finally:
                release.set()
                server.shutdown()
                server.server_close()
                thread.join()

    def test_upstream_headers_are_awaited_before_downstream_headers(self):
        opened = threading.Event()
        release = threading.Event()

        class Upstream:
            def __iter__(self):
                yield b'data: {"response":"ok"}\n'
                yield b'data: [DONE]\n'

            def close(self):
                pass

        def open_delayed(*args):
            opened.set()
            if not release.wait(5):
                raise RuntimeError('test did not release upstream')
            return Upstream()

        handler = proxy.Handler
        with patch.object(proxy, 'POOL', SimpleNamespace(pick=lambda **kw: SimpleNamespace(uid='fixture'))), \
             patch.object(handler, '_model_precheck', return_value=None), \
             patch.object(handler, '_effective_realm', return_value='cn'), \
             patch.object(handler, '_key_id_for_usage', return_value=None), \
             patch.object(proxy, 'enforce_model_context'), \
             patch.object(proxy.trae_accounts, 'ensure_personal_account'), \
             patch.object(proxy, '_open_solo_chat', side_effect=open_delayed), \
             patch.object(proxy, 'record_usage'):
            server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            conn = None
            try:
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=2)
                payload = {'model': 'minimax-m3', 'messages': [{'role': 'user', 'content': 'hi'}], 'stream': True}
                conn.request('POST', '/v1/chat/completions', json.dumps(payload), {'Content-Type': 'application/json'})
                self.assertTrue(opened.wait(2))
                conn.sock.settimeout(0.15)
                with self.assertRaises(TimeoutError):
                    conn.sock.recv(1, socket.MSG_PEEK)
                release.set()
                conn.sock.settimeout(2)
                response = conn.getresponse()
                self.assertEqual(response.status, 200)
                self.assertIn(b'[DONE]', response.read())
            finally:
                release.set()
                if conn:
                    conn.close()
                server.shutdown()
                server.server_close()
                thread.join()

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
