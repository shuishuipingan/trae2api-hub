# -*- coding: utf-8 -*-
"""Offline regression for the agent-v3 create_agent_task transport (issue #35)."""
import base64
import datetime
import hashlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
import zlib
from types import SimpleNamespace
from unittest import mock

import trae_agent_v3 as V


def data_url(raw, mime="image/png"):
    return "data:%s;base64,%s" % (mime, base64.b64encode(raw).decode("ascii"))


def sse(event, obj):
    return ("event: %s\ndata: %s\n\n" % (event, json.dumps(obj, ensure_ascii=False))).encode("utf-8")


class FakeResponse(io.BytesIO):
    def __init__(self, body=b"", status=200):
        super().__init__(body if isinstance(body, bytes) else body.encode("utf-8"))
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


ACCOUNT = {"uid": "fixture-uid-1214", "token": "fixture-token",
           "device_id": "123456789012345", "machine_id": "a" * 64,
           "realm": "cn", "extra": {}}
MODEL = "deepseek-v4.1-flash-1214"


class CryptoBackendTests(unittest.TestCase):
    def test_aes256_block_matches_trae_client_reference(self):
        import trae_client as tc
        for _ in range(4):
            key, block = os.urandom(32), os.urandom(16)
            ref = tc._encrypt_block(block, tc._expand_key(key))
            self.assertEqual(V._FastAES256(key).encrypt_block(block), ref)

    def test_nist_aes256_gcm_vectors(self):
        key, nonce = bytes(32), bytes(12)
        self.assertEqual(V._pure_gcm_encrypt(key, nonce, b"", b"").hex(),
                         "530f8afbc74536b9a963b4f1c4cb738b")
        self.assertEqual(
            V._pure_gcm_encrypt(key, nonce, bytes(16), b"").hex(),
            "cea7403d4d606b6e074ec5d3baf39d18d0d1c8a799996bf0265b98b5d48ab919")

    def test_pure_backend_roundtrip_tamper_and_optional_native_agreement(self):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except Exception:                              # noqa: BLE001
            AESGCM = None
        for size in (0, 1, 15, 16, 17, 63, 64, 1000):
            key, nonce = os.urandom(32), os.urandom(12)
            aad, plaintext = b"1700000000", os.urandom(size)
            pure = V._pure_gcm_encrypt(key, nonce, plaintext, aad)
            if AESGCM is not None:
                self.assertEqual(pure, AESGCM(key).encrypt(nonce, plaintext, aad))
            self.assertEqual(V.gcm_encrypt(key, nonce, plaintext, aad), pure)
            self.assertEqual(V._pure_gcm_decrypt(key, nonce, pure, aad), plaintext)
            tampered = pure[:-1] + bytes([pure[-1] ^ 1])
            with self.assertRaises(Exception):
                V._pure_gcm_decrypt(key, nonce, tampered, aad)
            with self.assertRaises(Exception):
                V._pure_gcm_decrypt(key, nonce, pure, b"1700000001")

    def test_payload_encryption_roundtrip_and_wire_format(self):
        fixed_salt, fixed_nonce = bytes(range(8)), bytes(range(12))
        enc = V.encrypt_payload(b'{"hello":"world"}', salt=fixed_salt,
                                nonce=fixed_nonce, requested_at=1700000000)
        self.assertEqual(enc["request_pin"], "0001020304050607")
        self.assertEqual(enc["requested_at"], "1700000000")
        blob = base64.b64decode(enc["body"])
        self.assertEqual(blob[:12], fixed_nonce)
        self.assertGreaterEqual(len(blob), 12 + 16 + len('{"hello":"world"}'))
        key = V.derive_key(bytes.fromhex(V.DEFAULT_BASE_KEY_HEX), fixed_salt)
        self.assertEqual(V.gcm_decrypt(key, fixed_nonce, blob[12:], b"1700000000"),
                         b'{"hello":"world"}')
        self.assertEqual(V.decrypt_payload(enc["body"], enc["request_pin"], enc["requested_at"]),
                         b'{"hello":"world"}')
        with self.assertRaises(Exception):
            V.decrypt_payload(enc["body"], enc["request_pin"], "1700000001")


class FlattenAndBodyTests(unittest.TestCase):
    def test_current_turn_text_only_sends_no_historical_images(self):
        old = data_url(b"OLD-PNG", "image/png")
        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": [{"type": "text", "text": "old"},
                                         {"type": "image_url", "image_url": {"url": old}}]},
            {"role": "assistant", "content": "previous answer"},
            {"role": "user", "content": "new text only"},
        ]
        uploaded = []
        body = V.build_task_body(ACCOUNT, {"model": MODEL, "messages": messages}, MODEL,
                                 effort="high",
                                 uploader=lambda a, d, m: uploaded.append((d, m)) or "id")
        self.assertEqual(uploaded, [])
        prompt = json.loads(body["render_context"]["variables"])["input"]
        self.assertIn(V.HISTORICAL_IMAGE_PLACEHOLDER, prompt)
        self.assertEqual(json.loads(prompt.rsplit("\n", 1)[1]),
                         {"role": "user", "content": "new text only"})
        self.assertNotIn("[Image #", prompt)
        self.assertEqual([m["type"] for m in body["user_input"]["messages"]], ["text"])
        self.assertNotIn("image_id", body["user_input"]["messages"][0])

    def test_current_turn_image_is_uploaded_and_marked(self):
        png = b"PNG-CURRENT"
        current = data_url(png, "image/png")
        old_img = data_url(b"OLD", "image/png")
        messages = [
            {"role": "user", "content": [{"type": "text", "text": "old"},
                                         {"type": "image_url", "image_url": {"url": old_img}}]},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "look here:"},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": current}}]},
        ]
        uploaded = []
        body = V.build_task_body(ACCOUNT, {"messages": messages}, MODEL,
                                 uploader=lambda a, d, m: uploaded.append((d, m)) or "img-current-1")
        self.assertEqual(uploaded, [(png, "image/png")])
        prompt = json.loads(body["render_context"]["variables"])["input"]
        self.assertIn("[Image #1]", prompt)
        self.assertIn(V.HISTORICAL_IMAGE_PLACEHOLDER, prompt)
        msgs = body["user_input"]["messages"]
        self.assertEqual([m["type"] for m in msgs], ["text", "image"])
        self.assertEqual(msgs[1], {"type": "image", "image_id": "img-current-1"})
        query = json.loads(body["user_input"]["query"])
        self.assertEqual(query[0]["type"], "text")
        self.assertEqual(query[1], {"type": "image", "data": {"image_id": "img-current-1"}})
        self.assertEqual(body["query"], body["user_input"]["query"])

    def test_image_in_first_user_of_a_split_turn_is_current(self):
        png = b"FIRST-USER-IMAGE"
        messages = [
            {"role": "user", "content": [{"type": "text", "text": "body"},
                                         {"type": "image_url", "image_url": {"url": data_url(png)}}]},
            {"role": "user", "content": "memos_context"},
            {"role": "user", "content": "system-reminder"},
        ]
        uploaded = []
        body = V.build_task_body(ACCOUNT, {"messages": messages}, MODEL,
                                 uploader=lambda a, d, m: uploaded.append(d) or "img-first")
        self.assertEqual(uploaded, [png])
        self.assertEqual([m["type"] for m in body["user_input"]["messages"]], ["text", "image"])

    def test_two_current_images_and_legacy_placeholders(self):
        a, b, old = b"ONE", b"TWO", b"OLD"
        messages = [
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": data_url(old, "image/jpeg")}},
                                         {"type": "text", "text": "first"}]},
            {"role": "assistant", "content": "answer"},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": data_url(a, "image/png")}},
                {"type": "text", "text": "and"},
                {"type": "image_url", "image_url": {"url": data_url(b, "image/webp")}},
            ]},
        ]
        uploaded = []
        body = V.build_task_body(ACCOUNT, {"messages": messages}, MODEL,
                                 uploader=lambda acc, d, m: uploaded.append((d, m)) or ("id-%d" % len(uploaded)))
        self.assertEqual(uploaded, [(a, "image/png"), (b, "image/webp")])
        prompt = json.loads(body["render_context"]["variables"])["input"]
        self.assertIn("[Image #1]", prompt)
        self.assertIn("[Image #2]", prompt)
        self.assertEqual([m.get("image_id") for m in body["user_input"]["messages"] if m["type"] == "image"],
                         ["id-1", "id-2"])

    def test_tool_continuation_does_not_reupload_old_image(self):
        messages = [
            {"role": "user", "content": [{"type": "text", "text": "see"},
                                         {"type": "image_url", "image_url": {"url": data_url(b"OLD")}}]},
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": "call_1", "type": "function",
                             "function": {"name": "weather", "arguments": '{"city":"Paris"}'}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "sunny"},
        ]
        uploaded = []
        body = V.build_task_body(ACCOUNT, {"messages": messages}, MODEL,
                                 uploader=lambda a, d, m: uploaded.append(d) or "x")
        self.assertEqual(uploaded, [])
        prompt = json.loads(body["render_context"]["variables"])["input"]
        self.assertIn("weather", prompt)
        self.assertIn("sunny", prompt)
        self.assertIn(V.HISTORICAL_IMAGE_PLACEHOLDER, prompt)

    def test_parallel_results_keep_order_and_ids_before_next_user_turn(self):
        messages = [
            {"role": "user", "content": "Read both records."},
            {"role": "assistant", "tool_calls": [
                {"id": cid, "function": {"name": "lookup", "arguments": {"record": cid}}}
                for cid in ("first", "second")]},
            {"role": "tool", "tool_call_id": "second", "content": "  second line 1\nsecond line 2\n"},
            {"role": "tool", "tool_call_id": "first", "content": "first result"},
        ]
        prompt, _, _ = V.flatten_messages(messages)
        transcript, cue = prompt.rsplit("\n", 1)
        rows = [json.loads(line) for line in transcript.split("\n")[1:]]
        self.assertEqual([call["id"] for call in rows[1]["tool_calls"]], ["first", "second"])
        self.assertEqual(rows[2:], messages[2:])
        self.assertIn("There is no new user message", cue)

        new_user = {"role": "user", "content": "Now compare both."}
        followup, _, _ = V.flatten_messages(messages + [new_user])
        self.assertTrue(followup.startswith(transcript + "\n"))
        self.assertEqual(json.loads(followup.rsplit("\n", 1)[1]), new_user)

    def test_invalid_current_image_fails_but_old_remote_image_is_only_text(self):
        with self.assertRaises(V.AgentV3ImageError):
            V.build_task_body(ACCOUNT, {"messages": [
                {"role": "user", "content": [{"type": "image_url",
                                              "image_url": {"url": "https://example.invalid/a.png"}}]}]},
                MODEL, uploader=lambda a, d, m: "x")
        with self.assertRaises(V.AgentV3ImageError):
            V.build_task_body(ACCOUNT, {"messages": [
                {"role": "user", "content": [{"type": "image_url",
                                              "image_url": {"url": "data:image/png;base64,@@@"}}]}]},
                MODEL, uploader=lambda a, d, m: "x")
        body = V.build_task_body(ACCOUNT, {"messages": [
            {"role": "user", "content": [{"type": "image_url",
                                          "image_url": {"url": "https://example.invalid/a.png"}}]},
            {"role": "assistant", "content": "ok"},
            {"role": "user", "content": "no image now"}]}, MODEL,
            uploader=lambda a, d, m: "x")
        self.assertIn(V.HISTORICAL_IMAGE_PLACEHOLDER,
                      json.loads(body["render_context"]["variables"])["input"])

    def test_desktop_dict_account_view_resolves_userId_as_uid(self):
        view = {"userId": "1001", "token": "tok", "device_id": "123456789012345",
                "machine_id": "b" * 64, "realm": "cn", "refreshToken": "rt"}
        body = V.build_task_body(view, {"messages": [{"role": "user", "content": "hi"}]},
                                 MODEL, uploader=lambda *a: "x")
        self.assertEqual(body["user_id"], "1001")
        self.assertEqual(body["extra"]["auth_token"], "tok")
        headers = V.build_headers(view)
        self.assertEqual(headers["X-Uid"], "1001")
        self.assertEqual(headers["X-Device-Id"], "123456789012345")
        self.assertEqual(headers["Authorization"], "Cloud-IDE-JWT tok")
        # Trae CN 2026-12-26 起对 create_agent_task 校验这两个头，缺一即 4011
        self.assertTrue(headers.get("X-Helios"))
        self.assertTrue(headers.get("X-Medusa"))

    def test_body_fields_effort_system_and_memory_flags(self):
        messages = [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "hello"},
        ]
        body = V.build_task_body(ACCOUNT, {"messages": messages}, MODEL, effort="extra_high",
                                 uploader=lambda a, d, m: "x",
                                 now=datetime.datetime(2026, 12, 21, 23, 0, 0))
        self.assertEqual(body["agent_type"], "solo_agent")
        self.assertEqual(body["function"], "solo_agent")
        self.assertEqual(body["config_name"], MODEL)
        self.assertEqual(body["model_name"], MODEL)
        self.assertEqual(body["mode_type"], 2)
        self.assertIs(body["is_solo_mode"], True)
        self.assertEqual(body["reasoning_effort_level"], "extra_high")
        self.assertEqual(body["agent_version"], "v3")
        self.assertEqual(body["session_type"], "side_chat")
        self.assertEqual(body["permission_profile_id"], "auto_approval")
        self.assertEqual(body["agent_type"], "solo_agent")
        self.assertEqual(body["extra"], {"auth_token": "fixture-token", "user_scope": "marscode"})
        self.assertEqual(body["user_id"], ACCOUNT["uid"])
        self.assertEqual(body["device_id"], ACCOUNT["device_id"])
        self.assertEqual(body["ide_version"], V.CLIENT_VERSION)
        self.assertTrue(body["conversation_id"] and body["session_id"])
        cfg = body["extra_config"]
        self.assertFalse(cfg["enable_chat_memory_user_config"])
        self.assertFalse(cfg["enable_cloud_memory_client_config"])
        self.assertFalse(cfg["enable_core_memory"])
        self.assertTrue(cfg["disable_parallel_agent"])
        variables = json.loads(body["render_context"]["variables"])
        self.assertEqual(json.loads(variables["input"].split("\n", 1)[1]), messages[1])
        self.assertEqual(variables["agent_type"], "solo_agent")
        self.assertTrue(variables["is_solo_mode"])
        self.assertEqual(variables["custom_agent_prompt"], "Be brief.")
        self.assertEqual(variables["date"], "2026-12-21")
        self.assertEqual(variables["unique_user_id"], ACCOUNT["device_id"])
        self.assertEqual(body["raw_rules"][0]["content"], "Be brief.")
        self.assertIsInstance(body["render_context"]["variables"], str)

    def test_tools_mcp_declaration_and_tool_choice(self):
        tools = [
            {"type": "function", "function": {
                "name": "weather", "description": "Weather lookup",
                "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}},
            {"type": "function", "function": {"name": "calc", "description": "", "parameters": {}}},
        ]
        payload = {"messages": [{"role": "user", "content": "hi"}], "tools": tools}
        body = V.build_task_body(ACCOUNT, payload, MODEL, uploader=lambda *a: "x")
        servers = body["mcp_tool_list"]
        self.assertEqual(len(servers), 1)
        server = servers[0]
        self.assertEqual(server["server_name"], "client")
        self.assertEqual(server["defer_loading_server_name"], "client")
        self.assertEqual([t["name"] for t in server["tools"]], ["weather", "calc"])
        self.assertEqual(server["tools"][0]["full_label"], "weather")
        self.assertEqual(server["tools"][0]["description"], "Weather lookup")
        self.assertIsInstance(server["tools"][0]["input_schema"], str)
        self.assertEqual(json.loads(server["tools"][0]["input_schema"]),
                         tools[0]["function"]["parameters"])
        self.assertEqual(body["mcp_tool_name"], {"client": ["weather", "calc"]})
        # Trae CN 2026-12-26 起要求 available_tool_list >= 10 项；网关补 16 个占位槽
        self.assertEqual(len(body["available_tool_list"]), 16)
        self.assertTrue(all(str(x).startswith("__trae_client_tool_slot_")
                            for x in body["available_tool_list"]))
        # tool_choice none strips tools
        body_none = V.build_task_body(ACCOUNT, dict(payload, tool_choice="none"), MODEL,
                                      uploader=lambda *a: "x")
        self.assertEqual(body_none["mcp_tool_list"], [])
        self.assertEqual(body_none["mcp_tool_name"], {})
        # named tool_choice narrows the declaration
        body_named = V.build_task_body(ACCOUNT, dict(payload, tool_choice={
            "type": "function", "function": {"name": "calc"}}), MODEL, uploader=lambda *a: "x")
        self.assertEqual(body_named["mcp_tool_name"], {"client": ["calc"]})


class UploadTests(unittest.TestCase):
    def setUp(self):
        V.clear_image_cache()

    def tearDown(self):
        V.clear_image_cache()

    def opener_factory(self, override="ovr-123", commit_fails=False, hosts=("up.example.com",)):
        requests = []
        responses = []

        def opener(req, timeout=None):
            requests.append(req)
            url = req.full_url
            if url.endswith(V.UPLOAD_URL_PATH):
                body = {"session_key": "sk-fixture",
                        "store_infos": [{"auth": "Bearer upload-auth", "store_uri": "img/store/abc.png"}],
                        "upload_hosts": list(hosts)}
                return FakeResponse(json.dumps(body))
            if req.get_method() == "PUT":
                return FakeResponse(b"", 200)
            if url.endswith(V.UPLOAD_COMMIT_PATH):
                if commit_fails:
                    raise urllib.error.HTTPError(url, 500, "commit failed", {}, io.BytesIO(b"{}"))
                return FakeResponse(json.dumps({"override_resource_id": override} if override else {}))
            raise AssertionError("unexpected URL %s" % url)

        return requests, opener

    def test_three_step_upload_headers_crc_and_cache(self):
        requests, opener = self.opener_factory()
        raw = b"\x89PNG\r\n\x1a\nfake-image-bytes"
        image_id = V.upload_image(ACCOUNT, raw, "image/png", opener=opener)
        self.assertEqual(image_id, "ovr-123")
        self.assertEqual([r.get_method() for r in requests], ["POST", "PUT", "POST"])
        meta_req, put_req, commit_req = requests
        self.assertEqual(meta_req.full_url, V.AGENT_V3_ORIGIN + V.UPLOAD_URL_PATH)
        meta_body = json.loads(meta_req.data)
        self.assertEqual(meta_body["biz_type"], "image")
        self.assertEqual(len(meta_body["targets"]), 1)
        self.assertTrue(meta_body["targets"][0].endswith(".png"))
        headers = {k.lower(): v for k, v in meta_req.headers.items()}
        self.assertEqual(headers["authorization"], "Cloud-IDE-JWT fixture-token")
        self.assertEqual(headers["x-app-id"], V.APP_ID)
        self.assertEqual(headers["x-device-id"], ACCOUNT["device_id"])
        self.assertEqual(put_req.full_url, "https://up.example.com/img/store/abc.png")
        self.assertEqual(put_req.data, raw)
        put_headers = {k.lower(): v for k, v in put_req.headers.items()}
        self.assertEqual(put_headers["authorization"], "Bearer upload-auth")
        self.assertEqual(put_headers["content-crc32"], "%08x" % (zlib.crc32(raw) & 0xffffffff))
        self.assertEqual(put_headers["content-type"], "image/png")
        self.assertEqual(commit_req.full_url, V.AGENT_V3_ORIGIN + V.UPLOAD_COMMIT_PATH)
        commit_body = json.loads(commit_req.data)
        self.assertEqual(commit_body, {"oids": ["img/store/abc.png"],
                                       "success_oids": ["img/store/abc.png"],
                                       "session_key": "sk-fixture", "biz_type": "image"})
        # cached per (uid, sha256): no network on repeat
        self.assertEqual(V.upload_image(ACCOUNT, raw, "image/png", opener=opener), "ovr-123")
        self.assertEqual(len(requests), 3)
        # another account must upload its own copy
        other = dict(ACCOUNT, uid="other-uid")
        self.assertEqual(V.upload_image(other, raw, "image/png", opener=opener), "ovr-123")
        self.assertEqual(len(requests), 6)

    def test_failed_commit_is_non_fatal_and_uses_store_uri(self):
        requests, opener = self.opener_factory(override=None, commit_fails=True)
        raw = b"jpeg-bytes"
        self.assertEqual(V.upload_image(ACCOUNT, raw, "image/jpeg", opener=opener),
                         "img/store/abc.png")
        self.assertEqual([r.get_method() for r in requests], ["POST", "PUT", "POST"])

    def test_wrapped_result_and_failed_put(self):
        requests = []

        def opener(req, timeout=None):
            requests.append(req)
            if req.full_url.endswith(V.UPLOAD_URL_PATH):
                inner = {"session_key": "s", "store_infos": [
                    {"auth": "a", "store_uri": "uri/x", "override_resource_id": "ovr-wrap"}],
                    "upload_hosts": ["https://up.example"]}
                return FakeResponse(json.dumps({"Result": inner}))
            if req.get_method() == "PUT":
                return FakeResponse(b"")
            return FakeResponse("{}")

        self.assertEqual(V.upload_image(ACCOUNT, b"abc", "image/png", opener=opener), "ovr-wrap")
        self.assertEqual(requests[1].full_url, "https://up.example/uri/x")

        def failing(req, timeout=None):
            if req.full_url.endswith(V.UPLOAD_URL_PATH):
                return FakeResponse(json.dumps({"store_infos": [{"auth": "", "store_uri": "u"}],
                                                "upload_hosts": ["up.example"]}))
            raise urllib.error.HTTPError(req.full_url, 413, "too large", {}, io.BytesIO(b"x"))

        V.clear_image_cache()
        with self.assertRaises(RuntimeError):
            V.upload_image(ACCOUNT, b"xyz", "image/png", opener=failing)


class OpenTaskTests(unittest.TestCase):
    def test_task_request_is_encrypted_with_pin_and_timestamp(self):
        captured = {}

        def opener(req, timeout=None):
            captured["req"] = req
            captured["timeout"] = timeout
            return FakeResponse(b"event: task_created\ndata: {}\n\n")

        body = {"agent_type": "solo_agent", "hello": "世界"}
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        resp = V.open_task(ACCOUNT, raw, timeout=42, opener=opener,
                           salt=bytes(range(8)), nonce=bytes(range(12)),
                           requested_at=1700000000)
        self.assertIsInstance(resp, FakeResponse)
        req = captured["req"]
        self.assertEqual(req.full_url, V.AGENT_V3_ORIGIN + V.TASK_PATH)
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(captured["timeout"], 42)
        headers = {k.lower(): v for k, v in req.headers.items()}
        self.assertEqual(headers["x-request-pin"], "0001020304050607")
        self.assertEqual(headers["x-requested-at"], "1700000000")
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(headers["accept"], "text/event-stream")
        self.assertEqual(headers["authorization"], "Cloud-IDE-JWT fixture-token")
        self.assertEqual(headers["x-user-region"], "CN")
        self.assertEqual(headers["package-type"], "stable_cn")
        self.assertEqual(headers["x-harness"], "1")
        self.assertEqual(headers["x-bridge-transport"], "aha")
        self.assertEqual(headers["x-app-id"], V.APP_ID)
        self.assertEqual(headers["x-device-id"], ACCOUNT["device_id"])
        self.assertEqual(headers["x-machine-id"], ACCOUNT["machine_id"])
        # Body is base64 text and decrypts to the exact plaintext JSON.
        decoded = V.decrypt_payload(req.data.decode("ascii"), headers["x-request-pin"],
                                    headers["x-requested-at"])
        self.assertEqual(json.loads(decoded.decode("utf-8")), body)
        with self.assertRaises(Exception):
            json.loads(req.data.decode("ascii"))  # not plaintext JSON


class ToolHistoryTests(unittest.TestCase):
    def setUp(self):
        V._TOOL_HISTORY.clear()
        self.addCleanup(V._TOOL_HISTORY.clear)
        self.messages = [{"role": "system", "content": "Keep this rule."},
                         {"role": "user", "content": "Start the sequence."}]
        self.tools = [{"type": "function", "function": {"name": "write"}}]
        self.call = {"id": "c", "function_call": {"name": "DeferExecuteTool"}}
        self.events = [
            self.history("u", "user"),
            ("thought", {"thought": "discovery", "reasoning_content": "lookup"}),
            self.history("a", "assistant", tool_calls=[
                {"id": "q", "function_call": {"name": "ToolSearch"}}]),
            self.history("t", "tool", tool_call_id="q"),
            ("thought", {"thought": "working", "reasoning_content": "dispatch"}),
            ("tool_call", {"toolcall_id": "c", "tool_name": "run_mcp",
                           "require_local_execution": True, "arguments": {
                               "server_name": "client", "tool_name": "write", "args": {"v": 1}}}),
            self.history("b", "assistant", tool_calls=[self.call]),
            ("turn_completion", {"task_completion": False}),
        ]

    @staticmethod
    def history(hid, role, **kw):
        messages = json.dumps({"raw_messages": [dict(kw, role=role)]})
        return "history", {"history_data": {"history_id": hid, "messages": messages}}

    def build(self, messages=None, tools=None, account=ACCOUNT, model=MODEL, scope="key"):
        turn = V.ToolTurn()
        payload = {"messages": messages or self.messages, "tools": tools or self.tools}
        body = V.build_task_body(account, payload, model, turn=turn, session_scope=scope)
        return body, turn

    def send(self, *streams):
        body, turn = self.build()
        streams = [FakeResponse(b"".join(sse(*e) for e in events)) for events in streams]
        with mock.patch.object(V, "open_task", side_effect=streams) as op:
            self.op = op
            result = V.collect_chat(turn.open(ACCOUNT, json.dumps(body).encode(), timeout=7))
        return result

    def first_turn(self):
        result = self.send(self.events)
        self.assertEqual((result["content"], result["reasoning"]), ("working", ""))
        self.assertEqual(result["finish_reason"], "tool_calls")
        calls = result["tool_calls"]
        self.assertEqual(calls[0]["function"]["name"], "write")
        calls[0]["function"]["arguments"] = '{"v":1}'  # SDK re-serialization
        self.messages += [{"role": "assistant", "content": "working", "tool_calls": calls},
                          {"role": "tool", "tool_call_id": "c", "content": "OK"}]

    def test_incremental_only_for_exact_prefix_and_call(self):
        self.first_turn()
        body, _ = self.build()
        self.assertEqual(body["history_id_list"], ["u", "a", "t", "b"])
        prompt = body["user_input"]["messages"][0]["text_content"]
        self.assertNotIn("Start the sequence", prompt)
        self.assertEqual(json.loads(prompt.split("\n")[1]), self.messages[-1])
        self.assertEqual(body["raw_rules"][0]["content"], "Keep this rule.")
        a = self.messages[-2]
        changed = dict(a, tool_calls=[{"id": "c", "function": {"name": "write",
                                                              "arguments": '{"v":2}'}}])
        for kwargs in [
            {"scope": "another"}, {"model": "other"}, {"account": dict(ACCOUNT, uid="other")},
            {"tools": [dict(self.tools[0], function={"name": "write", "description": "new"})]},
            {"messages": [dict(self.messages[0], content="Edited")] + self.messages[1:]},
            {"messages": self.messages[:2] + [changed, self.messages[-1]]},
            {"messages": self.messages[:2] + [dict(a, content="Edited"), self.messages[-1]]},
            {"messages": self.messages[:-1] + [dict(self.messages[-1], tool_call_id="other")]},
            {"messages": self.messages + [{"role": "user", "content": "New task"}]},
        ]:
            with self.subTest(kwargs=kwargs):
                body, _ = self.build(**kwargs)
                self.assertEqual(body["history_id_list"], [])
                self.assertIn("Start the sequence", body["user_input"]["messages"][0]["text_content"])
        with mock.patch.object(V.time, "monotonic", return_value=float("inf")):
            self.assertEqual(self.build()[0]["history_id_list"], [])

    def test_parallel_results_require_each_call_exactly_once(self):
        events = self.events[:6] + [
            ("tool_call", dict(self.events[5][1], toolcall_id="d")),
            self.history("b", "assistant", tool_calls=[self.call, dict(self.call, id="d")]),
            self.events[-1]]
        result = self.send(events)
        self.messages.append({"role": "assistant", "content": result["content"],
                              "tool_calls": result["tool_calls"]})
        for ids, match in [(("d", "c"), True), (("c",), False), (("c", "c"), False)]:
            results = [{"role": "tool", "tool_call_id": i, "content": "ok"} for i in ids]
            self.assertEqual(bool(self.build(self.messages + results)[0]["history_id_list"]), match)

    def test_bad_history_or_incomplete_stream_cannot_seed_a_turn(self):
        for index, replacement in [
            (0, ("history", {"history_data": "bad"})),
            (3, self.history("t", "tool", tool_call_id="other")),
            (3, self.history("u", "tool", tool_call_id="q")),
            (6, self.history("b", "assistant", tool_calls=[dict(self.call, id="other")])),
            (7, ("turn_completion", {"finish_reason": "length"})),
        ]:
            events = self.events[:]
            events[index] = replacement
            self.send(events)
            self.assertFalse(len(V._TOOL_HISTORY))
        with mock.patch.object(V, "_HISTORY_LIMIT", 3):
            self.send(self.events)
        with self.assertRaises(V.AgentV3EmptyResponse):
            self.send(self.events[:-1])
        self.assertFalse(len(V._TOOL_HISTORY))

    def test_expired_history_retries_once_before_output_only(self):
        self.first_turn()
        expired = ("error", {"code": 4000105})
        ok = [("thought", {"thought": "done"}), ("turn_completion", {})]
        self.assertEqual(self.send([expired], ok)["content"], "done")
        first, second = [json.loads(c.args[1]) for c in self.op.call_args_list]
        self.assertTrue(first["history_id_list"])
        self.assertEqual(second["history_id_list"], [])
        self.assertIn("Start the sequence", second["user_input"]["messages"][0]["text_content"])
        self.assertEqual(first["conversation_id"], second["conversation_id"])
        self.assertNotEqual(first["session_id"], second["session_id"])
        with self.assertRaises(V.AgentV3RemoteError):
            self.send([expired], [expired])
        self.assertEqual(self.op.call_count, 2)
        for stream in [[ok[0], expired], [("error", {"code": 4011})]]:
            with self.assertRaises(V.AgentV3RemoteError):
                self.send(stream)
            self.assertEqual(self.op.call_count, 1)

    def test_normal_answer_keeps_reasoning_and_long_answers_stream(self):
        answer = [self.events[0], ("thought", {"reasoning_content": "r", "thought": "ok"}),
                  self.history("a", "assistant"), ("turn_completion", {})]
        result = self.send(answer)
        self.assertEqual((result["reasoning"], result["content"]), ("r", "ok"))
        def fragments():
            yield self.events[0]
            yield "thought", {"thought": "a" * 160}
            self.fail("first chunk must not wait for turn_completion")
        with mock.patch.object(V, "iter_events", return_value=fragments()):
            self.assertEqual(next(V.iter_deltas(None, {"write"}))[0]["content"], "a" * 160)


class DeltaParserTests(unittest.TestCase):
    def make_stream(self, events):
        return FakeResponse(b"".join(sse(name, obj) for name, obj in events))

    def test_text_reasoning_usage_and_completion(self):
        stream = self.make_stream([
            ("task_created", {"task_id": "t", "agent_run_id": "r"}),
            ("model_config", {"model_name": "deepseek-v4.1-flash-1214__max"}),
            ("thought", {"reasoning_content": "think-1"}),
            ("thought", {"thought": "Hel"}),
            ("thought", {"thought": "lo"}),
            ("thought", {"reasoning_content": "think-2"}),
            ("token_usage", {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14,
                             "reasoning_tokens": 2, "cache_read_input_tokens": 3}),
            ("turn_completion", {"task_completion": True}),
        ])
        deltas = list(V.iter_deltas(stream))
        content = "".join((d or {}).get("content", "") for d, _r, _u in deltas)
        reasoning = "".join((d or {}).get("reasoning_content", "") for d, _r, _u in deltas)
        self.assertEqual((content, reasoning), ("Hello", "think-1think-2"))
        finish = [r for _d, r, _u in deltas if r]
        self.assertEqual(finish, ["stop"])
        usage = [u for _d, _r, u in deltas if u]
        self.assertEqual(usage[0]["prompt_tokens"], 10)
        self.assertEqual(usage[0]["reasoning_tokens"], 2)
        self.assertEqual(usage[0]["cache_read_input_tokens"], 3)
        self.assertEqual(V.collect_chat(self.make_stream([
            ("thought", {"thought": "answer"}),
            ("turn_completion", {"task_completion": True})]))["content"], "answer")

    def test_run_mcp_tool_call_unwraps_and_merges_fragments(self):
        events = [
            ("task_created", {"task_id": "t"}),
            ("tool_call", {"toolcall_id": "call_1", "agent_run_id": "run_1", "tool_name": "run_mcp",
                           "arguments": json.dumps({"server_name": "client", "tool_name": "weather",
                                                    "args": {"city": "Par"}})}),
            ("tool_call", {"toolcall_id": "call_1", "agent_run_id": "run_1", "tool_name": "run_mcp",
                           "arguments": json.dumps({"server_name": "client", "tool_name": "weather",
                                                    "args": {"city": "Paris"}})}),
            ("tool_call", {"toolcall_id": "call_2", "agent_run_id": "run_1", "tool_name": "run_mcp",
                           "arguments": json.dumps({"server_name": "client", "tool_name": "calc",
                                                    "args": "{\"expr\":\"1"})}),
            ("tool_call", {"toolcall_id": "call_2", "agent_run_id": "run_1", "tool_name": "run_mcp",
                           "arguments": json.dumps({"server_name": "client", "tool_name": "calc",
                                                    "args": "+1\"}"})}),
            ("turn_completion", {"task_completion": True}),
        ]
        deltas = list(V.iter_deltas(self.make_stream(events), allowed_names={"weather", "calc"}))
        call_deltas = [d for d, _r, _u in deltas if d and d.get("tool_calls")]
        self.assertEqual(len(call_deltas), 1)
        calls = call_deltas[0]["tool_calls"]
        self.assertEqual([c["function"]["name"] for c in calls], ["weather", "calc"])
        self.assertEqual([c["id"] for c in calls], ["call_1", "call_2"])
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"city": "Paris"})
        self.assertEqual(json.loads(calls[1]["function"]["arguments"]), {"expr": "1+1"})
        self.assertEqual([c["index"] for c in calls], [0, 1])
        finish = [r for _d, r, _u in deltas if r]
        self.assertEqual(finish, ["tool_calls"])

    def test_native_tool_call_and_parallel_order(self):
        events = [
            ("tool_call", {"toolcall_id": "skip", "tool_name": "unlisted_probe",
                           "arguments": {}}),
            ("tool_call", {"toolcall_id": "c1", "tool_name": "web_search",
                           "arguments": {"query": "x"}}),
            ("tool_call", {"toolcall_id": "c2", "tool_name": "run_mcp",
                           "arguments": json.dumps({"server_name": "client", "tool_name": "weather",
                                                    "args": {"city": "Tokyo"}})}),
            ("token_usage", {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}),
            ("turn_completion", {"task_completion": True}),
        ]
        deltas = list(V.iter_deltas(self.make_stream(events), allowed_names={"web_search", "weather"}))
        calls = next(d for d, _r, _u in deltas if d and d.get("tool_calls"))["tool_calls"]
        self.assertEqual([c["function"]["name"] for c in calls], ["web_search", "weather"])
        self.assertEqual([c["index"] for c in calls], [0, 1])
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"query": "x"})
        self.assertEqual(json.loads(calls[1]["function"]["arguments"]), {"city": "Tokyo"})
        usage = [u for _d, _r, u in deltas if u][0]
        self.assertEqual(usage["total_tokens"], 8)

    def test_run_mcp_full_label_resolves_to_declared_name(self):
        events = [
            ("tool_call", {"toolcall_id": "c9", "tool_name": "run_mcp",
                           "arguments": json.dumps({"server_name": "client",
                                                    "tool_name": "client_weather",
                                                    "args": {"city": "Rome"}})}),
            ("turn_completion", {"task_completion": True}),
        ]
        deltas = list(V.iter_deltas(self.make_stream(events), allowed_names={"weather"}))
        calls = next(d for d, _r, _u in deltas if d and d.get("tool_calls"))["tool_calls"]
        self.assertEqual(calls[0]["function"]["name"], "weather")
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"city": "Rome"})

    def test_unlisted_tool_does_not_leave_a_tool_calls_finish(self):
        events = [
            ("thought", {"reasoning_content": "reasoning is separate"}),
            ("thought", {"thought": "visible text"}),
            ("tool_call", {"toolcall_id": "c1", "tool_name": "unlisted_probe", "arguments": {}}),
            ("turn_completion", {"task_completion": True, "finish_reason": "tool_use"}),
        ]
        result = V.collect_chat(self.make_stream(events), allowed_names=set())
        self.assertEqual(result["tool_calls"], [])
        self.assertEqual(result["finish_reason"], "stop")
        self.assertEqual(result["content"], "visible text")

    def test_dispatch_collisions_resolve_only_client_side_calls(self):
        names = {"Agent", "client_Agent"}
        _, _, declared = V._tool_specs({"tools": [{"name": name} for name in names]})
        self.assertEqual(set(declared), names)
        def call(cid, name, server="client", local=True):
            return "tool_call", {"toolcall_id": cid, "tool_name": "run_mcp",
                                 "require_local_execution": local, "arguments": {
                                     "server_name": server, "tool_name": name, "args": {}}}
        result = V.collect_chat(self.make_stream([
            ("tool_call", {"toolcall_id": "builtin", "tool_name": "Agent"}),
            call("other", "Agent", server="other"), call("remote", "Agent", local=False),
            call("first", "client_client_Agent"), call("second", "client_Agent"),
            ("turn_completion", {})]), allowed_names=names)
        self.assertEqual([(t["id"], t["function"]["name"]) for t in result["tool_calls"]],
                         [("first", "Agent"), ("second", "client_Agent")])

    def test_unlisted_tool_without_visible_output_is_not_an_empty_success(self):
        events = [
            ("tool_call", {"toolcall_id": "c1", "tool_name": "unlisted_probe", "arguments": {}}),
            ("turn_completion", {"task_completion": True, "finish_reason": "tool_use"}),
        ]
        with self.assertRaises(V.AgentV3EmptyResponse):
            V.collect_chat(self.make_stream(events), allowed_names={"lookup_probe"})

    def test_error_event_and_silent_empty_completion(self):
        stream = self.make_stream([("error", {"code": 4026, "message": "context too long"})])
        with self.assertRaises(V.AgentV3RemoteError) as caught:
            list(V.iter_deltas(stream))
        self.assertEqual(caught.exception.code, 4026)

        silent = self.make_stream([("obtain_context", {"contexts": ["chat_memory"]}),
                                   ("turn_completion", {"task_completion": False})])
        with self.assertRaises(V.AgentV3EmptyResponse):
            list(V.iter_deltas(silent))

        premature = self.make_stream([("thought", {"thought": "partial"})])
        with self.assertRaises(V.AgentV3EmptyResponse):
            list(V.iter_deltas(premature))

    def test_http_200_json_error_is_not_treated_as_empty_stream(self):
        stream = FakeResponse(json.dumps({"code": 4011, "message": "rate limited"}).encode())
        with self.assertRaises(V.AgentV3RemoteError) as caught:
            list(V.iter_deltas(stream))
        self.assertEqual(caught.exception.code, 4011)


if __name__ == "__main__":
    unittest.main()
