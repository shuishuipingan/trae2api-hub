# -*- coding: utf-8 -*-
"""Offline SOLO routing fixtures; run with python -m unittest test_issue_solo_groups."""
import http.client
from http.server import ThreadingHTTPServer
from itertools import product
import io
import json
import os
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.error import HTTPError

import trae_proxy as P


AGENT = "solo_agent_remote"
WORK = "solo_work_lite"
ENDPOINT = "https://trae-api-cn.mchost.guru/api/agent/v3/llm_utils_chat"
SEED = "Doubao-Seed-Code"
QWEN = "qwen3.8-flash"
# Fixed expectations, not computed from the production resolver or alias table.
CASES = (
    (SEED, SEED), ("Seed-Code", SEED), ("seedcode", SEED),
    ("Seed-Code-solo", SEED), ("Doubao-Seed-Code-solo", SEED),
    (QWEN, QWEN), ("Qwen3.8-Flash", QWEN), ("qwen3-8-flash", QWEN),
    ("Qwen3.8-Flash-solo", QWEN), ("qwen3.8-flash-solo", QWEN),
)
MESSAGES = [{"role": "user", "content": "hi"}]
USAGE = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
ACCOUNT = SimpleNamespace(realm="cn", uid="fixture-uid", token="fixture-token",
                          extra={"device_id": "fixture-device", "machine_id": "fixture-machine"})


def wait_closed(response, timeout=2.0):
    """Wait for the handler thread to close an upstream fixture response.

    The handler closes the upstream right after the client body is written, so
    a client that already read the last byte can observe `.closed` first. The
    assertion stays strict (the upstream must always be closed); only the
    observation is bounded instead of racing the server thread.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if response.closed:
            return True
        time.sleep(0.005)
    return response.closed


SUCCESS = (
    b'event:progress_notice\n'
    b'data:{"response":"fixture "}\n'
    b'data:{"response":"reply","finish_reason":"stop","prompt_tokens":3,'
    b'"completion_tokens":2,"total_tokens":5}\n'
    b'data:[DONE]\n'
)


class _TransportFixture:
    def setUp(self):
        self.requests = []
        self.responses = []
        self.frames = SUCCESS
        upstream = mock.patch.object(P.urllib.request, "urlopen", side_effect=self.fixture)
        self.addCleanup(upstream.stop)
        upstream.start()

    def fixture(self, request, timeout=None):
        self.requests.append(request)
        response = io.BytesIO(self.frames)
        self.responses.append(response)
        return response

    def assert_request(self, key, function):
        req = self.requests[-1]
        self.assertEqual(req.full_url, ENDPOINT)
        self.assertEqual(req.get_method(), "POST")
        body = json.loads(req.data)
        self.assertEqual((body["function"], body["model"], body["config_name"]),
                         (function, key, key))
        self.assertTrue(body["stream"])
        self.assertTrue(wait_closed(self.responses[-1]))


class SoloTransport(_TransportFixture, unittest.TestCase):
    def test_catalog_groups_and_all_work_models(self):
        # DeepSeek-V4.1-Flash-1214：官方只在 solo_agent / solo_agent_remote 下发，
        # 因此也归 SOLO_AGENT_ONLY（走 solo_agent_remote）。
        self.assertEqual(P.SOLO_AGENT_ONLY, {SEED, QWEN, "deepseek-v4.1-flash-1214"})
        canonical = set(P.SOLO_MODEL_ALIASES.values())
        cn_agent_keys = {m["key"] for m in P.trae_catalog.all_models("cn")
                         if "solo_agent" in m.get("groups", ())}
        self.assertEqual(len(canonical), 21)
        self.assertEqual(canonical, cn_agent_keys)
        for key in canonical:
            with self.subTest(key=key):
                self.assertIn(key, P.SOLO_AGENT_MODELS)
                self.assertEqual(P.solo_function_for(key),
                                 AGENT if key in {SEED, QWEN, "deepseek-v4.1-flash-1214"} else WORK)
        for alias, key in CASES:
            with self.subTest(alias=alias):
                self.assertEqual(P._solo_agent_only_key(alias), key)
        for alias in ("glm-5.3", "GLM-5.3-solo", "provider/Seed-Code", "qoder/Qwen3.8-Flash"):
            with self.subTest(alias=alias):
                self.assertIsNone(P._solo_agent_only_key(alias))

    def test_real_request_and_successful_sse_parse(self):
        for alias, key in (*CASES, ("GLM-5.3", "glm-5.3"), ("glm-5.3-solo", "glm-5.3")):
            with self.subTest(alias=alias):
                result = P.trae_solo_chat(ACCOUNT, {"model": alias, "messages": MESSAGES})
                self.assert_request(key, AGENT if key in {SEED, QWEN} else WORK)
                self.assertEqual(result["model"], key)
                self.assertEqual(result["content"], "fixture reply")
                self.assertEqual(result["finish_reason"], "stop")
                self.assertEqual(result["usage"], USAGE)
        self.assertEqual(len(self.requests), len(CASES) + 2)

    def test_business_error_closes_response_and_is_reported(self):
        self.frames = b'data:{"code":4001,"message":"fixture error"}\n'
        with self.assertRaisesRegex(RuntimeError, "solo error 4001: fixture error"):
            P.trae_solo_chat(ACCOUNT, {"model": "Seed-Code", "messages": MESSAGES})
        self.assert_request(SEED, AGENT)

    def test_1214_omits_config_name_and_routes_to_agent_remote(self):
        """Legacy fallback path for 1214 (TRAE_AGENT_V3_DISABLE=1): no config_name."""
        key = "deepseek-v4.1-flash-1214"
        with mock.patch.dict(os.environ, {"TRAE_AGENT_V3_DISABLE": "1"}):
            for alias in (key, "DeepSeek-V4.1-Flash-1214"):
                with self.subTest(alias=alias):
                    result = P.trae_solo_chat(ACCOUNT, {"model": alias, "messages": MESSAGES})
                    req = self.requests[-1]
                    body = json.loads(req.data)
                    self.assertEqual(body["function"], AGENT)      # 走 solo_agent_remote
                    self.assertEqual(body["model"], key)
                    self.assertNotIn("config_name", body)          # 唯独它不能带
                    self.assertEqual(result["model"], key)
            # 对照：兄弟模型仍必须带 config_name
            P.trae_solo_chat(ACCOUNT, {"model": "DeepSeek-V4.1-Flash", "messages": MESSAGES})
            sibling = json.loads(self.requests[-1].data)
            self.assertEqual(sibling["config_name"], "deepseek-v4.1-flash")


class SoloHTTP(_TransportFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory(prefix="solo-routing-")
        self.addCleanup(directory.cleanup)
        self.pool = mock.Mock()
        self.pool.pick.return_value = ACCOUNT
        account = P.trae_accounts.Account(vars(ACCOUNT), directory=directory.name)
        self.pool.pick_for_session.side_effect = lambda **kw: None if kw["exclude"] else account
        self.pool.accounts = [account]
        self.pool.count_ready.return_value = 1
        self.pool.guard.return_value = (True, "", "")
        self.raw = mock.Mock(side_effect=P._trae_client.UpstreamError(4008, "raw fixture intentionally stopped"))
        self.qoder = mock.Mock(side_effect=AssertionError("unexpected Qoder route"))
        self.entry = {}
        config = mock.patch.multiple(P, POOL=self.pool, ACCOUNTS_DIR=directory.name,
                                     trae_open_chat=self.raw, record_usage=mock.Mock(),
                                     record_error=mock.Mock(), identify_key=lambda _: self.entry,
                                     auth_required=lambda: False)
        self.addCleanup(config.stop)
        config.start()
        qoder = mock.patch.object(P.Handler, "_handle_qoder_chat", self.qoder)
        self.addCleanup(qoder.stop)
        qoder.start()
        fallback = mock.patch.dict(os.environ, {"TRAE_AGENT_UI_FALLBACK": "0"})
        self.addCleanup(fallback.stop)
        fallback.start()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def post(self, path, model, stream=False, headers=None, **fields):
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            body = json.dumps({"model": model, "messages": MESSAGES, "stream": stream, **fields})
            conn.request("POST", path, body, {"Content-Type": "application/json", **(headers or {})})
            with conn.getresponse() as response:
                return response.status, response.read().decode("utf-8")
        finally:
            conn.close()

    def test_aliases_and_versioned_endpoints_reach_same_transport(self):
        for path in ("/v1/chat/completions", "/chat/completions", "/v1/agent/chat", "/agent/chat"):
            for alias, key in CASES:
                with self.subTest(path=path, alias=alias):
                    before = len(self.requests)
                    status, body = self.post(path, alias)
                    self.assertEqual(status, 200, body)
                    result = json.loads(body)
                    self.assertEqual(result["model"], alias)
                    self.assertEqual(result["choices"][0]["message"]["content"], "fixture reply")
                    self.assertEqual(result["usage"], USAGE)
                    self.assertEqual(len(self.requests), before + 1)
                    self.assert_request(key, AGENT)
        self.raw.assert_not_called()
        self.qoder.assert_not_called()

    def test_client_stream_finishes(self):
        status, body = self.post("/v1/chat/completions", "Qwen3.8-Flash-solo", stream=True)
        self.assertEqual(status, 200, body)
        chunks = [line.removeprefix("data: ") for line in body.splitlines() if line.startswith("data: ")]
        self.assertEqual(chunks[-1], "[DONE]")
        frames = list(map(json.loads, chunks[:-1]))
        choices = [f["choices"][0] for f in frames if f.get("choices")]
        usage = next(f for f in frames if f.get("usage"))
        self.assertEqual(usage["usage"], USAGE)
        self.assertEqual("".join(c["delta"].get("content", "") for c in choices), "fixture reply")
        self.assertEqual(choices[-1]["finish_reason"], "stop")
        self.assert_request(QWEN, AGENT)

    def test_explicit_solo_session_sticks_per_key_and_falls_back(self):
        with mock.patch.object(P.trae_accounts, "_ACTIVE_POOL", None):
            pool = P.trae_accounts.AccountPool(P.ACCOUNTS_DIR)
        first, second = (
            P.trae_accounts.Account({**vars(ACCOUNT), "uid": uid, "expired_at": time.time() + 3600},
                                    directory=pool.dir)
            for uid in ("fixture-one", "fixture-two")
        )
        pool.accounts = [first, second]

        def picked(path, **kwargs):
            status, body = self.post(path, "GLM-5.3", **kwargs)
            self.assertEqual(status, 200, body)
            return P.record_usage.call_args.kwargs["account"]

        chat, agent = "/v1/chat/completions", "/v1/agent/chat"
        sid = "fixture-session"
        with mock.patch.object(P, "POOL", pool):
            self.entry["id"] = "fixture-key-a"
            # Same implicit conversation (first user message prefix) sticks to
            # one account even without any explicit session id.
            self.assertEqual(picked(chat), first.uid)
            self.assertEqual(picked(agent), first.uid)
            # A different conversation prefix still rotates to the next account.
            self.assertEqual(picked(chat, messages=[{"role": "user", "content": "another topic"}]),
                             second.uid)
            # Explicit session ids keep precedence and are isolated per API key.
            pool._weights.clear()
            self.assertEqual(picked(chat, headers={"X-Session-Id": sid}), first.uid)
            self.assertEqual(picked(agent, session_id=sid), first.uid)
            self.entry["id"] = "fixture-key-b"
            self.assertEqual(picked(agent, session_id=sid), second.uid)
            self.entry["id"] = "fixture-key-a"
            first.cooldown_until = time.time() + 60
            self.assertEqual(picked(chat, session_id=sid), second.uid)
            first.cooldown_until = 0
            self.assertEqual(picked(agent, metadata={"conversation_id": sid}), second.uid)

    def test_other_raw_chat_aliases_are_unchanged(self):
        for model in ("glm53", "glm-5.3-solo"):
            with self.subTest(model=model):
                self.raw.reset_mock()
                status, body = self.post("/v1/chat/completions", model)
                self.assertEqual(status, 429, body)
                self.raw.assert_called_once()
                self.assertEqual(self.raw.call_args.args[2]["model_name"], P.trae_catalog.resolve_upstream_key(model, realm="cn"))
        self.assertEqual(self.requests, [])

    def test_responses_route_solo_models_and_return_provider_usage(self):
        for path, alias, key, group in (("/v1/responses", "GLM-5.3", "glm-5.3", WORK),
                                        ("/responses", "DeepSeek-V4.1-Flash", "deepseek-v4.1-flash", WORK),
                                        ("/v1/responses", "Seed-Code-solo", SEED, AGENT)):
            with self.subTest(model=alias):
                status, body = self.post(path, alias, input="hi", instructions="Be concise.", max_output_tokens=16)
                self.assertEqual(status, 200, body)
                result = json.loads(body)
                self.assertEqual((result["object"], result["model"], result["status"]), ("response", alias, "completed"))
                self.assertEqual(result["output"][0]["content"][0]["text"], "fixture reply")
                self.assertEqual(result["usage"]["total_tokens"], 5)
                self.assert_request(key, group)
                sent = json.loads(self.requests[-1].data)
                self.assertEqual([m["role"] for m in sent["messages"]], ["system", "user"])
                self.assertEqual(sent["max_tokens"], 16)

    def test_other_responses_and_anthropic_keep_raw_transport(self):
        for path, model, payload in (("/v1/responses", "auto", {"input": "hi"}),
                                     ("/v1/messages", SEED, {"max_tokens": 32})):
            with self.subTest(path=path):
                self.raw.reset_mock()
                status, body = self.post(path, model, **payload)
                self.assertEqual(status, 429, body)
                self.raw.assert_called_once()
                self.assertEqual(self.raw.call_args.args[2]["model_name"], P.trae_catalog.resolve_upstream_key(model, realm="cn"))
        self.assertEqual(self.requests, [])

    def test_banned_alias_and_canonical_model_block_all_spellings(self):
        for banned in ("Doubao-Seed-Code", "Seed-Code"):
            with mock.patch.object(P.trae_settings, "banned_models", return_value=[banned.lower()]):
                for path in ("/v1/chat/completions", "/v1/agent/chat", "/v1/responses"):
                    for model in ("Seed-Code-solo", "Doubao-Seed-Code"):
                        with self.subTest(path=path, banned=banned, model=model):
                            status, body = self.post(path, model)
                            self.assertEqual(status, 400, body)
                            self.assertIn("封禁", body)
        self.pool.pick.assert_not_called()
        self.assertEqual(self.requests, [])

    def test_allowlist_only_matches_client_supplied_model(self):
        for permitted in ("Seed-Code", "Doubao-Seed-Code", "Seed-Code-solo"):
            self.entry["models"] = [permitted]
            status, body = self.post("/v1/chat/completions", permitted)
            self.assertEqual(status, 200, body)
            self.assert_request(SEED, AGENT)
            for model in ({"Seed-Code", "Doubao-Seed-Code", "Seed-Code-solo", QWEN} - {permitted}):
                with self.subTest(model=model, permitted=permitted):
                    status, body = self.post("/v1/agent/chat", model)
                    self.assertEqual(status, 400, body)
                    self.assertIn("模型限制不允许", body)
        self.assertEqual(len(self.requests), 3)

    def test_context_budget_keeps_requested_and_canonical_overrides(self):
        alias = "Seed-Code-solo"
        for configured in (alias, SEED):
            with self.subTest(configured=configured), mock.patch.object(
                    P.trae_settings, "model_context", return_value={configured: "1"}):
                status, body = self.post("/v1/chat/completions", alias)
                self.assertEqual(status, 400, body)
                self.assertIn("Configured local context budget exceeded", body)
        self.pool.pick.assert_not_called()
        self.assertEqual(self.requests, [])

    def test_intl_realm_binding_stops_cn_transport(self):
        # Every SOLO model is CN-only, not just the agent-only pair.
        self.entry["realm"] = "intl"
        for path in ("/v1/chat/completions", "/v1/agent/chat", "/v1/responses"):
            for model in ("Qwen3.8-Flash-solo", "GLM-5.3", "glm-5.3"):
                with self.subTest(path=path, model=model):
                    status, body = self.post(path, model)
                    self.assertEqual(status, 400, body)
                    self.assertIn("国内版", body)
        self.pool.pick.assert_not_called()
        self.assertEqual(self.requests, [])

    def test_u002_stops_without_reopening_or_cooling_other_models(self):
        account = self.pool.accounts[0]
        self.pool.pick.return_value = account
        self.addCleanup(P._clear_solo_v3_fallback, account)
        denial = {"code": 4011, "message": "access_rejected [U002]"}
        paths = (("/v1/chat/completions", False), ("/v1/chat/completions", True),
                 ("/v1/agent/chat", False), ("/v1/responses", False))
        models = ("glm-5.3", "deepseek-v4.1-flash-1214")
        for model, (path, stream), wire in product(models, paths, ("http", "sse", "nested")):
            with self.subTest(model=model, path=path, stream=stream, wire=wire):
                P._clear_solo_v3_fallback(account)

                def refused(*args, **kwargs):
                    if wire == "http":
                        raise HTTPError("https://fixture.invalid/", 403, "Forbidden",
                                        {}, io.BytesIO(json.dumps(denial).encode()))
                    obj = denial if wire == "sse" else {"error": dict(denial, code="4011")}
                    return io.BytesIO(b"event: error\n" + solo_frames(obj))

                with mock.patch.object(P, "_open_solo_chat", side_effect=refused) as solo, \
                        mock.patch.object(P.trae_agent_v3, "open_task", side_effect=refused) as v3, \
                        mock.patch.object(P, "trae_refresh_account") as refresh, \
                        mock.patch.object(P, "_rotate_agent_v3_conversation") as rotate:
                    fields = {"input": "hi"} if path == "/v1/responses" else {}
                    status, body = self.post(path, model, stream=stream, **fields)
                self.assertEqual(status, 403, body)
                error = json.loads(body)["error"]
                self.assertEqual((error["code"], error["type"]), (4011, "access_rejected"))
                self.assertIn("[U002]", error["message"])
                self.assertEqual((solo.call_count, v3.call_count),
                                 (1, 0) if model == "glm-5.3" else (0, 1))
                refresh.assert_not_called()
                rotate.assert_not_called()
                self.assertFalse(P._solo_v3_fallback_active(account))
                self.assertTrue(account.ready("minimax-m4"))
                # As in wait_closed(), the server's finally may follow the last byte.
                deadline = time.monotonic() + 2
                while account.inflight and time.monotonic() < deadline:
                    time.sleep(0.005)
                self.assertEqual((account.fails, account.inflight), (0, 0))
        P.record_usage.assert_not_called()

    def test_u002_stops_after_expired_tool_history(self):
        account = self.pool.accounts[0]
        self.pool.pick.return_value = account
        model = "deepseek-v4.1-flash-1214"
        fn = {"name": "lookup", "arguments": "{}"}
        messages = MESSAGES + [
            {"role": "assistant", "tool_calls": [{"id": "c", "type": "function", "function": fn}]},
            {"role": "tool", "tool_call_id": "c", "content": "OK"}]
        tools = [{"type": "function", "function": {"name": "lookup"}}]
        denial = {"code": "4011", "msg": "access_rejected [U002]"}
        for stream, wire in product((False, True), ("http", "sse", "data")):
            with self.subTest(stream=stream, wire=wire):
                expired = io.BytesIO(b"event: error\n" + solo_frames({"code": 4000105}))
                if wire == "http":
                    denied = HTTPError("https://fixture.invalid/", 403, "Forbidden",
                                       {}, io.BytesIO(json.dumps(denial).encode()))
                else:
                    prefix = b"event: error\n" if wire == "sse" else b""
                    denied = io.BytesIO(prefix + solo_frames({"error": denial}))
                with mock.patch.object(P.trae_agent_v3._TOOL_HISTORY, "get",
                                       return_value=(time.monotonic() + 60, ("u", "a"))), \
                        mock.patch.object(P.trae_agent_v3, "open_task", side_effect=[expired, denied]) as op, \
                        mock.patch.object(P, "_rotate_agent_v3_conversation") as rotate, \
                        mock.patch.object(P, "trae_refresh_account") as refresh:
                    status, body = self.post("/v1/chat/completions", model, stream=stream,
                                             messages=messages, tools=tools)
                self.assertEqual([json.loads(c.args[1])["history_id_list"]
                                  for c in op.call_args_list], [["u", "a"], []])
                self.assertEqual(status, 403, body)
                error = json.loads(body)["error"]
                self.assertEqual((error["code"], error["type"]), (4011, "access_rejected"))
                self.assertIn("[U002]", error["message"])
                rotate.assert_not_called()
                refresh.assert_not_called()
                self.assertTrue(wait_closed(expired) and wait_closed(denied))
                self.assertEqual(account.fails, 0)
                self.assertTrue(account.ready("minimax-m4"))
        P.record_usage.assert_not_called()

    def test_u002_closes_rotated_stream_without_a_third_request(self):
        limit = io.BytesIO(b"event: error\n" + solo_frames({"code": 4011, "message": "rate limit"}))
        denied = io.BytesIO(b"event: error\n" + solo_frames(
            {"code": 4011, "message": "access_rejected [U002]"}))
        with mock.patch.object(P.trae_agent_v3, "open_task", side_effect=[limit, denied]) as op, \
                mock.patch.object(P, "_rotate_agent_v3_conversation", return_value=True) as rotate:
            status, body = self.post("/v1/chat/completions", "deepseek-v4.1-flash-1214")
        self.assertEqual(status, 403, body)
        self.assertEqual(json.loads(body)["error"]["type"], "access_rejected")
        self.assertEqual(op.call_count, 2)
        rotate.assert_called_once()
        self.assertTrue(wait_closed(limit))
        self.assertTrue(wait_closed(denied))

    def test_stream_fallback_pins_only_on_success(self):
        self.addCleanup(P._clear_solo_v3_fallback, ACCOUNT)
        self.frames = solo_frames({"code": 4011, "message": "rate limit"})
        ok = (b'event: thought\ndata: {"thought":"OK"}\n\n'
              b'event: turn_completion\ndata: {"task_completion":true}\n\n')
        for path, success in product(("/v1/chat/completions", "/v1/responses"), (False, True)):
            with self.subTest(path=path, success=success):
                P._clear_solo_v3_fallback(ACCOUNT)
                denied = HTTPError("https://fixture.invalid/", 403, "Forbidden", {},
                                   io.BytesIO(b'{"code":4011,"message":"access_rejected [U002]"}'))
                with mock.patch.object(P.trae_agent_v3, "open_task",
                                       side_effect=[io.BytesIO(ok) if success else denied]) as v3:
                    fields = {"input": "hi"} if path == "/v1/responses" else {}
                    status, body = self.post(path, "glm-5.3", stream=True, **fields)
                # Responses starts SSE before reading the upstream's first event.
                self.assertEqual(status, 200 if success or path == "/v1/responses" else 403, body)
                self.assertIn("OK" if success else "[U002]", body)
                self.assertEqual(P._solo_v3_fallback_active(ACCOUNT), success)
                v3.assert_called_once()

    def test_legacy_solo_4011_falls_back_to_agent_v3(self):
        """Issue #41: legacy llm_utils_chat 4011 retries over agent-v3; a second
        4011 on the task channel becomes 429 rate_limited (not an auth error)."""
        from unittest import mock as _mock
        self.frames = solo_frames({"code": 4011, "message": "fixture refusal"})
        P._clear_solo_v3_fallback(ACCOUNT)
        try:
            with _mock.patch.object(P.trae_agent_v3, "_urlopen", side_effect=self.fixture):
                for path in ("/v1/chat/completions", "/v1/agent/chat"):
                    self.frames = solo_frames({"code": 4011, "message": "fixture refusal"})
                    P._clear_solo_v3_fallback(ACCOUNT)
                    self.requests.clear()
                    status_code, body = self.post(path, "GLM-5.3")
                    self.assertEqual(status_code, 429, body)
                    error = json.loads(body)["error"]
                    self.assertEqual((error["code"], error["type"]), (4011, "rate_limited"))
                    # legacy SOLO request + agent-v3 open + one rotated conversation retry
                    self.assertEqual(len(self.requests), 3)
                    self.assertEqual(self.requests[0].full_url, ENDPOINT)
                    self.assertIn(P.trae_agent_v3.TASK_PATH, self.requests[1].full_url)
                    self.assertIn(P.trae_agent_v3.TASK_PATH, self.requests[2].full_url)
                    # both channels refused -> not pinned, next request tries legacy again
                    self.assertFalse(P._solo_v3_fallback_active(ACCOUNT))
        finally:
            P._clear_solo_v3_fallback(ACCOUNT)

    def test_legacy_solo_4011_success_on_agent_v3_pins_account(self):
        """When agent-v3 answers the model, the account is pinned for the TTL."""
        from unittest import mock as _mock
        ok = (b'event: thought\ndata:{"thought":"fallback ok"}\n\n'
              b'event: turn_completion\ndata:{"task_completion":true,"finish_reason":"stop"}\n\n')
        queue = [io.BytesIO(solo_frames({"code": 4011, "message": "fixture refusal"})),
                 io.BytesIO(ok)]
        P._clear_solo_v3_fallback(ACCOUNT)
        try:
            def fake(req, timeout=None):
                self.requests.append(req)
                return queue.pop(0)
            with _mock.patch.object(P.urllib.request, "urlopen", side_effect=fake), \
                    _mock.patch.object(P.trae_agent_v3, "_urlopen", side_effect=fake):
                status_code, body = self.post("/v1/chat/completions", "GLM-5.3")
            self.assertEqual(status_code, 200, body)
            self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "fallback ok")
            self.assertEqual(len(self.requests), 2)
            self.assertTrue(P._solo_v3_fallback_active(ACCOUNT))
            # pinned: the next turn skips legacy llm_utils_chat entirely
            queue.append(io.BytesIO(ok))
            with _mock.patch.object(P.trae_agent_v3, "_urlopen", side_effect=fake):
                status_code, body = self.post("/v1/chat/completions", "GLM-5.3")
            self.assertEqual(status_code, 200, body)
            self.assertEqual(len(self.requests), 3)
            self.assertEqual(self.requests[0].full_url, ENDPOINT)
            self.assertIn(P.trae_agent_v3.TASK_PATH, self.requests[1].full_url)
            self.assertIn(P.trae_agent_v3.TASK_PATH, self.requests[2].full_url)
        finally:
            P._clear_solo_v3_fallback(ACCOUNT)

    def test_provider_business_codes_keep_their_http_class(self):
        for code, status, kind in ((4008, 429, "quota_exceeded"),
                                   (4015, 403, "risk_control"),
                                   (4019, 403, "risk_control")):
            with self.subTest(code=code):
                for path in ("/v1/chat/completions", "/v1/agent/chat"):
                    self.frames = solo_frames({"code": code, "message": "fixture refusal"})
                    before = len(self.requests)
                    status_code, body = self.post(path, "GLM-5.3")
                    self.assertEqual(status_code, status, body)
                    error = json.loads(body)["error"]
                    self.assertEqual((error["code"], error["type"]), (code, kind))
                    self.assertNotIn("fixture refusal", json.dumps(error))
                    self.assertEqual(len(self.requests), before + 1)
                    self.assertEqual(self.http_closed(), True)
        P.record_usage.assert_not_called()
        self.raw.assert_not_called()

    def http_closed(self):
        return all(response.closed for response in self.responses)


def solo_frames(*objects):
    return b"".join(("data: " + json.dumps(obj) + "\n\n").encode() for obj in objects)


def response_events(body):
    return [json.loads(line[5:]) for line in body.splitlines() if line.startswith("data:")]


class SoloResponses(unittest.TestCase):
    def setUp(self):
        self.http = SoloHTTP("runTest")
        self.addCleanup(self.http.doCleanups)
        self.http.setUp()

    def post(self, **kwargs):
        return self.http.post("/v1/responses", "GLM-5.3", **kwargs)

    def test_text_arrives_before_the_upstream_finishes(self):
        release = threading.Event()

        class Paused(io.BytesIO):
            def __iter__(self):
                yield b'data:{"response":"first"}\n'
                if not release.wait(3):
                    raise TimeoutError("client did not receive the first delta")
                yield b'data:{"response":" second","finish_reason":"stop"}\n'

        upstream = Paused()
        with mock.patch.object(P.urllib.request, "urlopen", return_value=upstream):
            conn = http.client.HTTPConnection(*self.http.server.server_address, timeout=5)
            try:
                conn.request("POST", "/v1/responses", json.dumps({"model": "GLM-5.3", "input": "hi", "stream": True}))
                with conn.getresponse() as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.getheader("X-Trae-Realm"), "cn")
                    for line in resp:
                        if line.startswith(b"data:"):
                            event = json.loads(line[5:])
                            if event["type"] == "response.output_text.delta":
                                self.assertEqual(event["delta"], "first")
                                break
                    else:
                        self.fail("no text arrived while the provider was paused")
                    release.set()
                    end = response_events(resp.read().decode())[-1]
                    self.assertEqual(end["type"], "response.completed")
                    self.assertEqual(end["response"]["output_text"], "first second")
                    self.assertNotIn("usage", end["response"])
            finally:
                release.set()
                conn.close()
        self.assertTrue(wait_closed(upstream))

    def test_function_and_freeform_tools_round_trip_with_names_and_ids(self):
        raw_input = "hello\n世界"
        schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
        tools = [{"type": "function", "name": "read", "parameters": schema},
                 {"type": "namespace", "name": "editor", "tools": [
                     {"type": "custom", "name": "write", "format": {"type": "text"}}]}]
        first = {"type": "message", "role": "developer", "content": "Use the tools"}
        for streaming in (False, True):
            with self.subTest(stream=streaming):
                self.http.frames = solo_frames(
                    {"tool_calls": [{"index": 1, "id": "custom-1", "function_call": {
                        "name": "editor__write", "arguments": '{"input":'}},
                                    {"index": 0, "id": "fn-1", "function_call": {
                                        "name": "read", "arguments": '{"n":'}}]},
                    {"tool_calls": [{"index": 0, "function_call": {"arguments": "2}"}},
                                    {"index": 1, "function_call": {"arguments": json.dumps(raw_input) + "}"}}]},
                    {"finish_reason": "tool_calls", **USAGE})
                code, body = self.post(stream=streaming, tools=tools, input=[first, {"role": "user", "content": "go"}])
                self.assertEqual(code, 200, body)
                if streaming:
                    events = response_events(body)
                    self.assertEqual(events[-1]["type"], "response.completed")
                    response = events[-1]["response"]
                else:
                    response = json.loads(body)
                fn, custom = response["output"]
                self.assertEqual((fn["type"], fn["name"], fn["call_id"], json.loads(fn["arguments"])),
                                 ("function_call", "read", "fn-1", {"n": 2}))
                self.assertEqual((custom["type"], custom["namespace"], custom["name"], custom["call_id"], custom["input"]),
                                 ("custom_tool_call", "editor", "write", "custom-1", raw_input))
                self.assertEqual(response["usage"]["total_tokens"], 5)
                if streaming:
                    for typ, item, value in (("function_call_arguments", fn, fn["arguments"]),
                                             ("custom_tool_call_input", custom, raw_input)):
                        deltas = [e for e in events if e["type"] == "response." + typ + ".delta"]
                        self.assertEqual("".join(e["delta"] for e in deltas), value)
                        self.assertTrue(all(e["item_id"] == item["id"] for e in deltas))
                sent = json.loads(self.http.requests[-1].data)
                self.assertEqual([t["function"]["name"] for t in sent["tools"]], ["read", "editor__write"])
                self.assertEqual(json.loads(sent["tools"][0]["function"]["parameters"]), schema)
                self.assertEqual(sent["messages"][0]["role"], "system")
                self.http.frames = SUCCESS
                history = [first, fn, custom, {"type": "function_call_output", "call_id": "fn-1", "output": "read ok"},
                           {"type": "custom_tool_call_output", "call_id": "custom-1", "output": "write ok"}]
                code, body = self.post(input=history, tools=tools)
                self.assertEqual(code, 200, body)
                messages = json.loads(self.http.requests[-1].data)["messages"]
                self.assertEqual([(m["name"], m["tool_call_id"]) for m in messages if m["role"] == "tool"],
                                 [("read", "fn-1"), ("editor__write", "custom-1")])
                self.assertEqual(json.loads(messages[1]["tool_calls"][1]["function_call"]["arguments"]), {"input": raw_input})

    def test_malformed_usage_frame_still_terminates_the_stream(self):
        self.http.frames = solo_frames(
            {"response": "ok", "prompt_tokens": {"bad": 1},
             "completion_tokens": 2, "total_tokens": 3, "finish_reason": "stop"})
        status, body = self.post(stream=True, input="hi")
        self.assertEqual(status, 200, body)
        events = response_events(body)
        self.assertEqual(events[-1]["type"], "response.completed")
        self.assertEqual(events[-1]["response"]["output_text"], "ok")
        self.assertNotIn("usage", events[-1]["response"])

    def test_partial_streams_fail_once_without_executable_tools(self):
        for tail in (({"code": 4001, "message": "provider error"},), (),
                     ({"tool_calls": [{"function_call": {"name": "read", "arguments": '{"n":'}}]}, {"finish_reason": "stop"}),
                     ({"tool_calls": [{"function_call": {"name": "read", "arguments": "{}"}}]}, {"finish_reason": "length"})):
            with self.subTest(tail=tail):
                self.http.frames = solo_frames({"response": "partial"}, *tail)
                before = len(self.http.requests)
                code, body = self.post(stream=True, input="hi")
                self.assertEqual(code, 200, body)
                events = response_events(body)
                self.assertEqual([e["type"] for e in events if e["type"] in
                                  ("response.completed", "response.incomplete", "response.failed")], ["response.failed"])
                self.assertEqual(events[0]["response"]["id"], events[-1]["response"]["id"])
                self.assertEqual([e["sequence_number"] for e in events], list(range(1, len(events) + 1)))
                self.assertFalse(any(e.get("item", {}).get("type") in ("function_call", "custom_tool_call") for e in events))
                self.assertEqual(len(self.http.requests), before + 1)
                self.assertTrue(wait_closed(self.http.responses[-1]))
        P.record_usage.assert_not_called()

    def test_retry_before_output_keeps_solo_transport_and_response_id(self):
        for stream in (True, False):
            first = io.BytesIO(solo_frames({"code": 3003, "message": "upstream unavailable"}))
            second = io.BytesIO(SUCCESS)
            with self.subTest(stream=stream), mock.patch.object(
                    P.urllib.request, "urlopen", side_effect=[first, second]) as opened, mock.patch.object(P.time, "sleep"):
                status, body = self.post(input="retry", stream=stream)
                self.assertEqual(status, 200, body)
                self.assertEqual([call.args[0].full_url for call in opened.call_args_list], [ENDPOINT, ENDPOINT])
                self.assertTrue(wait_closed(first))
                self.assertTrue(wait_closed(second))
                if stream:
                    events = response_events(body)
                    starts = [e["response"]["id"] for e in events if e["type"] == "response.created"]
                    self.assertEqual(starts, [events[-1]["response"]["id"]])
                    self.assertEqual([e["sequence_number"] for e in events], list(range(1, len(events) + 1)))
                    self.assertEqual(events[-1]["type"], "response.completed")
                else:
                    self.assertEqual(json.loads(body)["output_text"], "fixture reply")

    def test_length_limit_on_plain_text_returns_incomplete(self):
        self.http.frames = solo_frames({"response": "short", "finish_reason": "length"})
        for streaming in (True, False):
            status, body = self.post(stream=streaming, input="hi")
            self.assertEqual(status, 200)
            if streaming:
                last = response_events(body)[-1]
                self.assertEqual(last["type"], "response.incomplete")
                obj = last["response"]
            else:
                obj = json.loads(body)
            self.assertEqual((obj["status"], obj["incomplete_details"]["reason"]), ("incomplete", "max_output_tokens"))

    def test_context_key_quota_and_invalid_images_stop_before_upstream(self):
        with mock.patch.object(P.trae_settings, "model_context", return_value={"glm-5.3": "1"}):
            status, body = self.post(input="some words")
            self.assertEqual(status, 400, body)
            self.assertIn("context budget", body)
        self.http.entry["models"] = [SEED]
        self.assertEqual(self.post(input="hi")[0], 400)
        self.http.entry.clear()
        self.http.pool.guard.return_value = (False, "daily_token_limit", "daily limit")
        status, body = self.post(input="hi")
        self.assertEqual(status, 429, body)
        self.http.pool.guard.return_value = (True, "", "")
        img = {"role": "user", "content": [{"type": "input_image", "image_url": "https://example.invalid/image"}]}
        self.assertEqual(self.post(input=[img], stream=True)[0], 400)
        self.assertEqual(self.post(input="next", previous_response_id="unknown")[0], 400)
        self.assertEqual(self.post(input=[])[0], 400)
        self.assertEqual(self.post(input=[{"type": "function_call_output", "call_id": "missing", "output": "x"}])[0], 400)
        self.assertEqual(self.http.requests, [])


class QuietHandler(P.Handler):
    def log_message(self, *args):
        pass


if __name__ == "__main__":
    unittest.main()
