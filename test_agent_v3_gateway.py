# -*- coding: utf-8 -*-
"""Gateway integration tests for the agent-v3 channel (issue #35)."""
import base64
import io
import json
import os
import tempfile
import unittest
import urllib.error
from contextlib import contextmanager
from types import SimpleNamespace
from unittest import mock

import trae_proxy as P
import trae_agent_v3 as V

MODEL = "deepseek-v4.1-flash-1214"
ALIAS = "DeepSeek-V4.1-Flash-1214"
PNG = "data:image/png;base64," + base64.b64encode(b"CURRENT-PNG").decode()

_V5_DISABLE_SAVED = None
_AGENT_V3_PIN = None


def setUpModule():
    # deepseek-v4.1-flash-1214 defaults to v5/generate; agent-v3 is exercised
    # here by pinning the model to that adapter with v5 switched off.
    global _V5_DISABLE_SAVED, _AGENT_V3_PIN
    _V5_DISABLE_SAVED = os.environ.get("TRAE_V5_DISABLE")
    os.environ["TRAE_V5_DISABLE"] = "1"
    _AGENT_V3_PIN = mock.patch.object(P, "AGENT_V3_MODELS", {MODEL})
    _AGENT_V3_PIN.start()


def tearDownModule():
    global _AGENT_V3_PIN
    if _AGENT_V3_PIN is not None:
        _AGENT_V3_PIN.stop()
        _AGENT_V3_PIN = None
    if _V5_DISABLE_SAVED is None:
        os.environ.pop("TRAE_V5_DISABLE", None)
    else:
        os.environ["TRAE_V5_DISABLE"] = _V5_DISABLE_SAVED


class FakeResponse(io.BytesIO):
    def __init__(self, body=b""):
        super().__init__(body)
        self.closed_flag = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def sse(events):
    out = []
    for name, obj in events:
        out.append(("event: %s\ndata: %s\n\n" % (name, json.dumps(obj, ensure_ascii=False))).encode("utf-8"))
    return FakeResponse(b"".join(out))


class StreamAdapterTests(unittest.TestCase):
    def test_iter_inner_sse_emits_openai_chunks_with_reasoning_and_usage(self):
        resp = sse([
            ("task_created", {"task_id": "t", "agent_run_id": "r"}),
            ("model_config", {"model_name": MODEL + "__max", "max_tokens": 128000}),
            ("thought", {"reasoning_content": "why"}),
            ("thought", {"thought": "Hel"}),
            ("thought", {"thought": "lo"}),
            ("token_usage", {"prompt_tokens": 11, "completion_tokens": 5, "total_tokens": 16,
                             "reasoning_tokens": 2, "cache_read_input_tokens": 4}),
            ("turn_completion", {"task_completion": True}),
        ])
        holder = {"solo_model": MODEL, "requested_model": ALIAS}
        frames = []
        for line in P.iter_inner_sse(resp, holder=holder):
            data = P.strip_data_prefix(line.decode("utf-8"))
            frames.append(json.loads(data))
        deltas = [f["choices"][0]["delta"] for f in frames if f.get("choices")]
        content = "".join(d.get("content", "") for d in deltas)
        reasoning = "".join(d.get("reasoning_content", "") for d in deltas)
        self.assertEqual((content, reasoning), ("Hello", "why"))
        finishes = [c["finish_reason"] for f in frames for c in (f.get("choices") or [])
                    if c.get("finish_reason")]
        self.assertEqual(finishes[-1], "stop")
        usage = next(f["usage"] for f in frames if f.get("usage"))
        self.assertEqual((usage["prompt_tokens"], usage["completion_tokens"], usage["total_tokens"]),
                         (11, 5, 16))
        self.assertEqual(usage["prompt_tokens_details"]["cached_tokens"], 4)
        self.assertEqual(usage["completion_tokens_details"]["reasoning_tokens"], 2)
        self.assertEqual(holder["usage"]["total_tokens"], 16)

    def test_aggregate_stream_builds_tool_calls_and_finish_reason(self):
        resp = sse([
            ("tool_call", {"toolcall_id": "call_a", "agent_run_id": "r", "tool_name": "run_mcp",
                           "arguments": json.dumps({"server_name": "client", "tool_name": "weather",
                                                    "args": {"city": "Paris"}})}),
            ("tool_call", {"toolcall_id": "call_b", "agent_run_id": "r", "tool_name": "web_search",
                           "arguments": {"query": "trae"}}),
            ("token_usage", {"prompt_tokens": 20, "completion_tokens": 7, "total_tokens": 27}),
            ("turn_completion", {"task_completion": True}),
        ])
        holder = {"solo_model": MODEL, "requested_model": ALIAS}
        obj = P.aggregate_stream(resp, ALIAS, None, holder=holder,
                                 allowed_names={"weather", "web_search"})
        message = obj["choices"][0]["message"]
        self.assertEqual(obj["choices"][0]["finish_reason"], "tool_calls")
        self.assertEqual([c["function"]["name"] for c in message["tool_calls"]],
                         ["weather", "web_search"])
        self.assertEqual(json.loads(message["tool_calls"][0]["function"]["arguments"]),
                         {"city": "Paris"})
        self.assertEqual(json.loads(message["tool_calls"][1]["function"]["arguments"]),
                         {"query": "trae"})
        self.assertEqual(obj["usage"]["total_tokens"], 27)

    def test_error_event_maps_business_codes_and_terminal_classes(self):
        resp = sse([("error", {"code": 4026, "message": "context too long"})])
        with self.assertRaises(P.UpstreamStatus) as caught:
            list(P.iter_inner_sse(resp, holder={"solo_model": MODEL}))
        self.assertEqual(caught.exception.status, 400)
        self.assertIn("4026", caught.exception.detail)
        resp = sse([("error", {"code": 4008, "message": "quota"})])
        with self.assertRaises(P.ProviderQuota):
            list(P.iter_inner_sse(resp, holder={"solo_model": MODEL}))
        resp = sse([("error", {"code": 4011, "message": "rate"})])
        with self.assertRaises(P.ProviderRateLimit):
            list(P.iter_inner_sse(resp, holder={"solo_model": MODEL}))

    def test_silent_completion_failure_is_502_not_empty_success(self):
        resp = sse([("obtain_context", {"contexts": ["chat_memory"]}),
                    ("turn_completion", {"task_completion": False})])
        with self.assertRaises(P.UpstreamStatus) as caught:
            list(P.iter_inner_sse(resp, holder={"solo_model": MODEL}))
        self.assertEqual(caught.exception.status, 502)
        self.assertIn("task_completion=false", caught.exception.detail)


class ChatAdapterTests(unittest.TestCase):
    def account(self):
        return SimpleNamespace(uid="acct-1214", token="tok-1214", realm="cn", extra={})

    def test_trae_solo_chat_uses_agent_v3_for_alias_and_returns_result(self):
        captured = {}

        def opener(acc, body_bytes, timeout=180, **kw):
            captured["acc"] = acc
            captured["body"] = json.loads(body_bytes.decode("utf-8"))
            return sse([
                ("thought", {"reasoning_content": "think"}),
                ("thought", {"thought": "Hi "}),
                ("thought", {"thought": "there"}),
                ("tool_call", {"toolcall_id": "c1", "tool_name": "run_mcp",
                               "arguments": json.dumps({"server_name": "client", "tool_name": "ping",
                                                        "args": {"x": 1}})}),
                ("token_usage", {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13,
                                 "cache_read_input_tokens": 2}),
                ("turn_completion", {"task_completion": True}),
            ])

        with mock.patch.object(P.trae_accounts, "ensure_personal_account"), \
                mock.patch.object(P, "AGENT_V3_MODELS", {MODEL}), \
                mock.patch.object(P, "_v5_enabled", return_value=False), \
                mock.patch.object(P.trae_agent_v3, "open_task", side_effect=opener) as op:
            result = P.trae_solo_chat(self.account(), {
                "model": ALIAS, "messages": [{"role": "user", "content": "hi"}],
                "tools": [{"type": "function", "function": {"name": "ping"}}],
                "reasoning_effort": "max"})
        op.assert_called_once()
        body = captured["body"]
        self.assertEqual(body["agent_type"], "solo_agent")
        self.assertEqual(body["config_name"], MODEL)
        self.assertEqual(body["model_name"], MODEL)
        self.assertEqual(body["mcp_tool_name"], {"client": ["ping"]})
        self.assertEqual(body["reasoning_effort_level"], "extra_high")
        self.assertEqual(body["extra"]["auth_token"], "tok-1214")
        self.assertEqual(captured["acc"]["uid"], "acct-1214")
        self.assertEqual(result["model"], MODEL)
        self.assertEqual(result["content"], "Hi there")
        self.assertEqual(result["reasoning"], "think")
        self.assertEqual(result["finish_reason"], "tool_calls")
        self.assertEqual(result["tool_calls"][0]["function"]["name"], "ping")
        self.assertEqual(json.loads(result["tool_calls"][0]["function"]["arguments"]), {"x": 1})
        self.assertEqual(result["usage"]["total_tokens"], 13)
        self.assertEqual(result["usage"]["prompt_tokens_details"]["cached_tokens"], 2)

    def test_disable_switch_keeps_legacy_solo_path(self):
        with mock.patch.dict(os.environ, {"TRAE_AGENT_V3_DISABLE": "1"}):
            self.assertFalse(P._agent_v3_enabled(MODEL))
            self.assertFalse(P._agent_v3_enabled(ALIAS))
        self.assertTrue(P._agent_v3_enabled(MODEL))
        self.assertTrue(P._agent_v3_enabled(ALIAS))
        self.assertTrue(P._agent_v3_enabled(MODEL + "-solo"))
        self.assertFalse(P._agent_v3_enabled("GLM-5.3"))


class OpenUpstreamRoutingTests(unittest.TestCase):
    def make_pool(self, account):
        pool = SimpleNamespace()
        pool.picked = []

        def pick_for_session(**kwargs):
            if pool.picked:
                return None
            pool.picked.append(kwargs)
            return account

        pool.pick_for_session = pick_for_session
        pool.guard = lambda *a, **k: (True, "", "")
        return pool

    def test_open_upstream_routes_agent_v3_uploads_images_and_reports_effort(self):
        directory = tempfile.TemporaryDirectory(prefix="agent-v3-")
        self.addCleanup(directory.cleanup)
        account = SimpleNamespace(uid="acct-1214", token="tok", realm="cn", extra={},
                                  enabled=True, note_success=lambda model=None: None)
        pool = self.make_pool(account)
        captured = {}
        uploads = []

        def fake_upload(acc, data, mime, **kw):
            uploads.append((acc["uid"], data, mime))
            return "image-id-current"

        def fake_open(acc, body_bytes, timeout=180, **kw):
            captured["acc"] = acc
            captured["body"] = json.loads(body_bytes.decode("utf-8"))
            captured["timeout"] = timeout
            return sse([("thought", {"thought": "ok"}),
                        ("turn_completion", {"task_completion": True})])

        payload = {"model": ALIAS, "max_tokens": 128000,
                   "reasoning_effort": "xhigh",
                   "messages": [{"role": "user", "content": [
                       {"type": "text", "text": "describe"},
                       {"type": "image_url", "image_url": {"url": PNG}}]}]}
        usage_ctx = {"session_scope": ("key", "fixture")}
        with mock.patch.object(P, "POOL", pool), \
                mock.patch.object(P, "ACCOUNTS_DIR", directory.name), \
                mock.patch.object(P, "_realm_ready_total", return_value=1), \
                mock.patch.object(P.trae_agent_v3, "upload_image", side_effect=fake_upload), \
                mock.patch.object(P.trae_agent_v3, "open_task", side_effect=fake_open):
            resp, used, body_bytes = P.open_upstream(
                payload, target_realm="cn", usage_ctx=usage_ctx, solo_model=MODEL)
        self.assertIs(used, account)
        self.assertEqual(uploads, [("acct-1214", b"CURRENT-PNG", "image/png")])
        body = captured["body"]
        self.assertEqual(body["agent_type"], "solo_agent")
        self.assertEqual(body["config_name"], MODEL)
        self.assertEqual(body["reasoning_effort_level"], "extra_high")
        self.assertEqual([m["type"] for m in body["user_input"]["messages"]], ["text", "image"])
        self.assertEqual(body["user_input"]["messages"][1]["image_id"], "image-id-current")
        self.assertEqual(json.loads(body_bytes)["model_name"], MODEL)
        self.assertEqual(usage_ctx["solo_transport"], "agent_v3")
        self.assertEqual(usage_ctx["effort"], "extra_high")
        self.assertEqual(usage_ctx["realm"], "cn")
        self.assertEqual(pool.picked[0]["model"], ALIAS)
        resp.close()

    def test_open_upstream_returns_400_on_invalid_image_without_calling_upstream(self):
        directory = tempfile.TemporaryDirectory(prefix="agent-v3-")
        self.addCleanup(directory.cleanup)
        account = SimpleNamespace(uid="acct-1214", token="tok", realm="cn", extra={},
                                  enabled=True, note_success=lambda model=None: None)
        pool = self.make_pool(account)
        payload = {"model": MODEL, "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "https://example.invalid/x.png"}}]}]}
        with mock.patch.object(P, "POOL", pool), \
                mock.patch.object(P, "ACCOUNTS_DIR", directory.name), \
                mock.patch.object(P, "_realm_ready_total", return_value=1), \
                mock.patch.object(P.trae_agent_v3, "open_task") as op:
            with self.assertRaises(P.UpstreamStatus) as caught:
                P.open_upstream(payload, target_realm="cn", solo_model=MODEL)
        self.assertEqual(caught.exception.status, 400)
        op.assert_not_called()

    def test_open_upstream_rebuilds_body_with_refreshed_token_after_401(self):
        directory = tempfile.TemporaryDirectory(prefix="agent-v3-")
        self.addCleanup(directory.cleanup)
        account = SimpleNamespace(uid="acct-1214", token="old-token", realm="cn", extra={},
                                  enabled=True, note_success=lambda model=None: None)
        pool = self.make_pool(account)
        attempts = []

        def open_side_effect(acc, body_bytes, timeout=180, **kw):
            attempts.append((acc["token"], json.loads(body_bytes.decode("utf-8"))["extra"]["auth_token"]))
            if len(attempts) == 1:
                raise urllib.error.HTTPError(
                    "https://api5-normal.mchost.guru/api/agent/v3/create_agent_task", 401,
                    "unauthorized", {}, io.BytesIO(b'{"code":1001,"message":"expired"}'))
            return sse([("thought", {"thought": "ok"}),
                        ("turn_completion", {"task_completion": True})])

        def fake_refresh(acc, realm=None, force=False):
            acc.token = "new-token"
            return True

        payload = {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]}
        with mock.patch.object(P, "POOL", pool), \
                mock.patch.object(P, "ACCOUNTS_DIR", directory.name), \
                mock.patch.object(P, "_realm_ready_total", return_value=1), \
                mock.patch.object(P, "trae_refresh_account", side_effect=fake_refresh) as refresh, \
                mock.patch.object(P.trae_agent_v3, "open_task", side_effect=open_side_effect):
            resp, used, body_bytes = P.open_upstream(payload, target_realm="cn", solo_model=MODEL)
        self.assertEqual(attempts, [("old-token", "old-token"), ("new-token", "new-token")])
        self.assertEqual(used.token, "new-token")
        self.assertTrue(refresh.called)
        self.assertEqual(json.loads(body_bytes)["extra"]["auth_token"], "new-token")
        resp.close()


class HTTPAgentV3Tests(unittest.TestCase):
    def setUp(self):
        self.account = SimpleNamespace(uid="acct-1214", token="tok", realm="cn", extra={},
                                       enabled=True, note_success=lambda model=None: None)
        self.usage_calls = []

    def request(self, stream, path="/v1/chat/completions", **extra):
        import http.client
        import threading
        from http.server import ThreadingHTTPServer

        class Quiet(P.Handler):
            def log_message(self, *args, **kwargs):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Quiet)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                payload = {"model": ALIAS, "stream": stream}
                if path == "/v1/responses":
                    payload["input"] = "hi"
                else:
                    payload["messages"] = [{"role": "user", "content": "hi"}]
                if path == "/v1/messages":
                    payload["max_tokens"] = 32
                payload.update(extra)
                conn.request("POST", path, json.dumps(payload),
                             {"Content-Type": "application/json"})
                resp = conn.getresponse()
                return resp.status, resp.read().decode("utf-8")
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    @contextmanager
    def mock_gateway(self, opener):
        pool = SimpleNamespace(pick=lambda **kw: self.account, pick_for_session=lambda **kw: self.account,
                               guard=lambda *a, **k: (True, "", ""), count_ready=lambda *a, **k: 1)
        with mock.patch.multiple(P, auth_required=lambda: False, identify_key=lambda _k: None,
                                 API_KEY=None, POOL=pool, record_usage=mock.Mock(),
                                 record_error=mock.Mock()), \
             mock.patch.object(P.Handler, "_model_precheck", return_value=None), \
             mock.patch.object(P.Handler, "_effective_realm", return_value="cn"), \
             mock.patch.object(P.Handler, "_key_id_for_usage", return_value=None), \
             mock.patch.object(P, "_realm_ready_total", return_value=1), \
             mock.patch.object(P.trae_accounts, "ensure_personal_account"), \
             mock.patch.object(V, "open_task", side_effect=opener) as op:
            yield op

    def test_tool_continuation_over_agent_v3_endpoints(self):
        events = [("thought", {"reasoning_content": "why"}), ("thought", {"thought": "Hello"}),
                  ("token_usage", {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}),
                  ("turn_completion", {"task_completion": True})]
        with self.mock_gateway(lambda *a, **k: sse(events)) as op:
            history = [
                {"role": "user", "content": "For now, reply with the old code."},
                {"role": "assistant", "content": "OLD"},
                {"role": "user", "content": "Use the new record instead. Reply with its code."},
            ]
            args = {"record": 2}
            call = {"name": "lookup", "arguments": json.dumps(args)}
            result = "record: 2\ncode: BLUE-817"
            chat = history + [
                {"role": "assistant", "tool_calls": [
                    {"id": "lookup-2", "type": "function", "function": call}]},
                {"role": "tool", "tool_call_id": "lookup-2", "content": result},
            ]
            responses = history + [
                {"type": "function_call", "call_id": "lookup-2", **call},
                {"type": "function_call_output", "call_id": "lookup-2", "output": result},
            ]
            anthropic = history + [
                {"role": "assistant", "content": [
                    {"type": "tool_use", "id": "lookup-2", "name": "lookup", "input": args}]},
                {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "lookup-2", "content": result}]},
            ]
            cases = [
                ("/v1/chat/completions", {"messages": chat}, (False, True)),
                ("/v1/responses", {"input": responses}, (False, True)),
                ("/v1/messages", {"messages": anthropic, "max_tokens": 32}, (False, True)),
                ("/v1/agent/chat", {"messages": chat}, (False,)),
            ]
            for path, fields, modes in cases:
                for stream in modes:
                    with self.subTest(path=path, stream=stream):
                        status, body = self.request(stream, path, **fields)
                        self.assertEqual(status, 200, body)
                        self.assertIn("Hello", body)
                        sent = json.loads(op.call_args.args[1])
                        prompt = sent["user_input"]["messages"][0]["text_content"]
                        self.assertEqual(json.loads(sent["query"])[0]["data"]["content"], prompt)
                        variables = json.loads(sent["render_context"]["variables"])
                        self.assertEqual(variables["input"], prompt)
                        _, *lines, continuation = prompt.split("\n")
                        rows = [json.loads(line) for line in lines]
                        self.assertEqual(rows[:3], history)
                        self.assertEqual(rows[3]["role"], "assistant")
                        self.assertEqual(rows[3]["tool_calls"], [{"id": "lookup-2", **call}])
                        self.assertEqual(rows[4:], [chat[-1]])
                        self.assertIn("Continue the current user task", continuation)
            self.assertEqual(op.call_count, sum(len(modes) for _, _, modes in cases))

    def test_http_agent_v3_only_exposes_client_tools(self):
        self.addCleanup(V._TOOL_HISTORY.clear)
        schema = {"type": "object", "properties": {}}
        fn = {"name": "lookup_probe", "description": "Test tool", "parameters": schema}

        def history(hid, **msg):
            return "history", {"history_data": {"history_id": hid, "messages": json.dumps(
                {"raw_messages": [msg]})}}

        events = [
            history("u", role="user"),
            ("thought", {"thought": "Visible reply"}),
            ("tool_call", {"toolcall_id": "fixture_hidden", "tool_name": "unlisted_probe",
                           "arguments": {}}),
            ("tool_call", {"toolcall_id": "fixture_client", "tool_name": "run_mcp",
                           "arguments": {"server_name": "client", "tool_name": "client_lookup_probe",
                                         "args": {}}}),
            history("a", role="assistant", tool_calls=[
                {"id": "fixture_client", "function_call": {"name": "DeferExecuteTool"}}]),
            ("turn_completion", {"task_completion": False, "finish_reason": "tool_use"}),
        ]
        def opener(account, body, timeout):
            if json.loads(body)["history_id_list"]:
                return sse([("thought", {"thought": "Finished"}), ("turn_completion", {})])
            return sse(events)

        cases = [
            ("/v1/chat/completions", {"type": "function", "function": fn}),
            ("/v1/messages", {"name": fn["name"], "description": fn["description"],
                              "input_schema": schema}),
            ("/v1/responses", {"type": "function", **fn}),
        ]
        with self.mock_gateway(opener) as op:
            for path, tool in cases:
                for stream in (True, False):
                    V._TOOL_HISTORY.clear()
                    requests = [({"tools": [tool]}, True), ({}, False)]
                    if path == "/v1/chat/completions":
                        requests.append(({"tools": [tool], "tool_choice": "none"}, False))
                        requests.append(({
                            "tools": [tool, {"type": "function", "function": {
                                **fn, "name": "unlisted_probe"}}],
                            "tool_choice": {"type": "function", "function": {"name": fn["name"]}},
                        }, True))
                    for extra, expect_tool in requests:
                        with self.subTest(path=path, stream=stream, expect_tool=expect_tool,
                                          tool_choice=extra.get("tool_choice")):
                            status, body = self.request(stream, path, **extra)
                            self.assertEqual(status, 200, body)
                            self.assertIn("Visible reply", body)
                            self.assertNotIn('"client_lookup_probe"', body)
                            self.assertNotIn('"unlisted_probe"', body)
                            self.assertEqual('"lookup_probe"' in body, expect_tool)
                            if expect_tool and "tool_choice" not in extra:
                                self.assertIn("fixture_client", body)
                                followup = self.tool_result(path, body, stream)
                                status, reply = self.request(stream, path, **extra, **followup)
                                self.assertEqual(status, 200, reply)
                                self.assertIn("Finished", reply)
                                sent = json.loads(op.call_args.args[1])
                                self.assertEqual(sent["history_id_list"], ["u", "a"])
                                text = sent["user_input"]["messages"][0]["text_content"]
                                self.assertEqual(json.loads(text.split("\n")[1])["content"], "OK")
            choice = {"type": "function", "namespace": "ns", "name": fn["name"]}
            tools = [{"type": "namespace", "name": "ns", "tools": [{"type": "function", **fn}]}]
            status, body = self.request(False, "/v1/responses", tools=tools, tool_choice=choice)
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(op.call_args.args[1])["mcp_tool_name"],
                             {"client": ["ns__lookup_probe"]})

    @staticmethod
    def tool_result(path, body, stream):
        first = {"role": "user", "content": "hi"}
        if stream:
            frames = [json.loads(l[6:]) for l in body.splitlines() if l.startswith("data: {")]
        if path == "/v1/responses":
            response = frames[-1]["response"] if stream else json.loads(body)
            items = response["output"]
            call = next(i for i in items if i["type"] == "function_call")
            return {"input": [first, *items, {"type": "function_call_output",
                                               "call_id": call["call_id"], "output": "OK"}]}
        if path == "/v1/messages":
            if stream:
                blocks = [f["content_block"] for f in frames if f["type"] == "content_block_start"]
                blocks[0]["text"] = "".join(f["delta"]["text"] for f in frames
                                            if "text" in f.get("delta", {}))
            else:
                blocks = json.loads(body)["content"]
            return {"messages": [first, {"role": "assistant", "content": blocks},
                                 {"role": "user", "content": [{"type": "tool_result",
                                   "tool_use_id": blocks[-1]["id"], "content": "OK"}]}]}
        if stream:
            deltas = [c["delta"] for f in frames for c in f.get("choices", [])]
            message = {"role": "assistant", "content": "".join(d.get("content") or "" for d in deltas),
                       "tool_calls": [c for d in deltas for c in d.get("tool_calls", [])]}
        else:
            message = json.loads(body)["choices"][0]["message"]
        return {"messages": [first, message, {"role": "tool", "content": "OK",
                                             "tool_call_id": message["tool_calls"][0]["id"]}]}

    def test_http_stream_and_nonstream_agent_v3(self):
        merged = [("task_created", {"task_id": "t"}),
                  ("thought", {"reasoning_content": "why"}),
                  ("thought", {"thought": "hello"}),
                  ("thought", {"thought": " world"}),
                  ("token_usage", {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10}),
                  ("turn_completion", {"task_completion": True})]
        opened = []

        def fake_open(acc, data, timeout=180, **kw):
            opened.append((acc["uid"], json.loads(data.decode("utf-8"))["model_name"]))
            return sse(merged)

        auth = mock.patch.multiple(P, auth_required=lambda: False, identify_key=lambda _k: None,
                                   API_KEY=None,
                                   record_usage=mock.Mock(side_effect=lambda *a, **k: self.usage_calls.append(k)),
                                   record_error=mock.Mock())
        auth.start()
        self.addCleanup(auth.stop)
        with mock.patch.object(P, "POOL", SimpleNamespace(pick=lambda **kw: self.account)), \
                mock.patch.object(P.Handler, "_model_precheck", return_value=None), \
                mock.patch.object(P.Handler, "_effective_realm", return_value="cn"), \
                mock.patch.object(P.Handler, "_key_id_for_usage", return_value=None), \
                mock.patch.object(P.trae_accounts, "ensure_personal_account"), \
                mock.patch.object(P.trae_agent_v3, "open_task", side_effect=fake_open):
            status, body = self.request(True)
            self.assertEqual(status, 200, body)
            lines = [line[6:] for line in body.splitlines() if line.startswith("data: ")]
            self.assertEqual(lines[-1], "[DONE]")
            frames = [json.loads(x) for x in lines[:-1]]
            deltas = [f["choices"][0]["delta"] for f in frames if f.get("choices")]
            self.assertEqual("".join(d.get("content", "") for d in deltas), "hello world")
            self.assertEqual("".join(d.get("reasoning_content", "") for d in deltas), "why")
            usage = next(f["usage"] for f in frames if f.get("usage"))
            self.assertEqual(usage["total_tokens"], 10)
            finishes = [c["finish_reason"] for f in frames for c in (f.get("choices") or [])
                        if c.get("finish_reason")]
            self.assertEqual(finishes, ["stop"])
            status, body = self.request(False)
            self.assertEqual(status, 200, body)
            obj = json.loads(body)
            self.assertEqual(obj["choices"][0]["message"]["content"], "hello world")
            self.assertEqual(obj["choices"][0]["message"]["reasoning_content"], "why")
            self.assertEqual(obj["choices"][0]["finish_reason"], "stop")
            self.assertEqual(obj["usage"]["total_tokens"], 10)
            self.assertEqual(opened, [("acct-1214", MODEL), ("acct-1214", MODEL)])
            self.assertEqual(len(self.usage_calls), 2)


if __name__ == "__main__":
    unittest.main()
