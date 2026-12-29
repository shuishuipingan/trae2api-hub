# -*- coding: utf-8 -*-
"""Regression tests for issues #38, #37, #28, #20 and local context reserve."""
import base64
import io
import json
import os
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import trae_accounts as A
import trae_client as C
import trae_proxy as P
import trae_usage as U
import trae_v5 as V


def _entitlement(total=850, consumed=268.04, packs=None):
    if packs is None:
        packs = [
            {"display_desc": "免费", "group_name": "免费", "expire_time": int(time.time()) + 86400,
             "entitlement_base_info": {"quota": {"enable_solo_agent": True}}},
            {"display_desc": "每月登录赠送", "group_name": "每月登录积分",
             "expire_time": int(time.time()) + 86400, "group_type": 3,
             "entitlement_base_info": {"quota": {"credits_limit": 500}},
             "usage": {"credits_amount": 268.04}},
            {"display_desc": "签到奖励", "group_name": "每日签到",
             "expire_time": int(time.time()) + 86400, "group_type": 1,
             "entitlement_base_info": {"quota": {"credits_limit": 100}}, "usage": {}},
            {"display_desc": "已用完", "group_name": "活动",
             "expire_time": int(time.time()) + 86400,
             "entitlement_base_info": {"quota": {"credits_limit": 50}},
             "usage": {"credits_amount": 50}},
        ]
    return {"realm": "cn", "ent_usage": {
        "is_credits_billing": True, "is_dollar_usage_billing": False,
        "usage_summary": {"total_amount": total, "consumed_amount": consumed},
        "user_entitlement_pack_list": packs,
    }}


class Issue38QuotaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def account(self, uid, entitlement=None):
        data = {"uid": uid, "realm": "cn", "token": "fixture-token",
                "refresh_token": "fixture-refresh", "enabled": True,
                "entitlement": entitlement}
        acc = A.Account(data, directory=self.tmp.name)
        acc.save()
        return acc

    def test_credit_remaining_and_exhausted_account_not_ready(self):
        live = self.account("fixture-live", _entitlement())
        self.assertAlmostEqual(live.credit_remaining(), 581.96, places=2)
        self.assertTrue(live.ready())
        dead = self.account("fixture-dead", _entitlement(total=100, consumed=100))
        self.assertEqual(dead.credit_remaining(), 0.0)
        self.assertFalse(dead.ready())
        self.assertEqual(dead.status(), "exhausted")
        unknown = self.account("fixture-unknown", {"realm": "cn", "ent_usage": {}})
        self.assertIsNone(unknown.credit_remaining())
        self.assertTrue(unknown.ready())

    def test_low_credit_floor_and_quota_refusal_until_fresh_snapshot(self):
        acc = self.account("fixture-floor", _entitlement(total=100, consumed=20))
        with mock.patch.object(A, "LOW_CREDIT_FLOOR", 100.0):
            self.assertFalse(acc.ready())
            self.assertEqual(acc.status(), "exhausted")
        acc.quota_refused_at = time.time()
        self.assertFalse(acc.ready())
        # Cooldown expiry alone must not bring a refused account back.
        acc.cooldown_until = 0.0
        self.assertFalse(acc.ready())
        self.assertEqual(acc.status(), "exhausted")
        # A fresh snapshot clears the refusal.
        acc.set_usage(entitlement=_entitlement(total=1000, consumed=0), persist=False)
        self.assertEqual(acc.quota_refused_at, 0.0)
        self.assertTrue(acc.ready())

    def test_4008_note_error_quarantines_account(self):
        acc = self.account("fixture-note", _entitlement())
        acc.note_error("Trae 4008: quota exhausted", code=4008, model="glm-5.3", cooldown=1800)
        self.assertGreater(acc.quota_refused_at, 0)
        self.assertGreater(acc.cooldown_until, time.time())
        acc.cooldown_until = 0.0
        self.assertFalse(acc.ready())

    def test_solo_4008_before_output_rotates_and_rebinds(self):
        first = self.account("fixture-first", _entitlement(total=100, consumed=0))
        second = self.account("fixture-second", _entitlement())

        class Pool:
            def __init__(self):
                self.accounts = [first, second]
                self.affinity = A.SessionAffinity()
                self.picked = []

            def get(self, uid):
                return next((a for a in self.accounts if a.uid == uid), None)

            def pick(self, realm=None, exclude=None, model=None, session_key=None, **kw):
                exclude = set(exclude or ())
                bound = self.affinity.get(session_key) if session_key else None
                order = sorted(self.accounts, key=lambda a: a.uid != bound)
                for acc in order:
                    if acc.uid not in exclude and acc.ready(model=model):
                        self.picked.append(acc.uid)
                        if session_key:
                            self.affinity.bind(session_key, acc.uid)
                        return acc
                return None

        pool = Pool()
        calls = []

        def fake_open(account, body, timeout):
            calls.append(account.uid)
            if len(calls) == 1:
                raise P.ProviderQuota()
            return io.BytesIO(
                b'data: {"response":"ok-after-rotate","finish_reason":"stop",'
                b'"prompt_tokens":10,"completion_tokens":2,"total_tokens":12}\n'
                b'data:[DONE]\n')

        class Handler(P.Handler):
            def __init__(self):
                self.path = "/v1/chat/completions"
                self.headers = {}
                self.frames = []
                self.status = None
                self.result = None

            def _model_precheck(self, *a, **k):
                return None

            def _effective_realm(self, model):
                return "cn"

            def _key_id_for_usage(self):
                return "fixture-key"

            def _json(self, status, obj):
                self.status, self.result = status, obj

            def _error(self, status, msg, kind=None):
                self.status, self.result = status, {"error": {"message": msg, "type": kind}}

            def _sse_begin(self):
                self.status = 200
                self.close_connection = False

            def _sse_write(self, frame):
                self.frames.append(frame)

            def _sse_end(self):
                pass

        handler = Handler()
        payload = {"model": "glm-5.3", "stream": True,
                   "messages": [{"role": "user", "content": "hello fixture"}]}
        with mock.patch.object(P, "POOL", pool), \
                mock.patch.object(P, "_open_solo_chat", side_effect=fake_open), \
                mock.patch.object(P, "enforce_model_context"), \
                mock.patch.object(P, "record_usage"), \
                mock.patch.object(P, "record_error"), \
                mock.patch.object(P, "log"):
            handler._handle_agent_solo(payload)
        self.assertEqual(calls, ["fixture-first", "fixture-second"])
        self.assertEqual(handler.status, 200)
        body = b"".join(handler.frames).decode("utf-8", "replace")
        self.assertIn("ok-after-rotate", body)
        self.assertFalse(first.ready())
        self.assertTrue(second.ready())
        # Affinity was rebound to the healthy account.
        self.assertEqual(len(pool.affinity.bindings), 1)
        self.assertEqual(next(iter(pool.affinity.bindings.values()))[0], "fixture-second")

    def test_solo_all_accounts_4008_returns_429(self):
        first = self.account("fixture-a", _entitlement())
        second = self.account("fixture-b", _entitlement())

        class Pool:
            def __init__(self):
                self.accounts = [first, second]
                self.affinity = A.SessionAffinity()

            def get(self, uid):
                return next((a for a in self.accounts if a.uid == uid), None)

            def pick(self, realm=None, exclude=None, model=None, session_key=None, **kw):
                exclude = set(exclude or ())
                for acc in self.accounts:
                    if acc.uid not in exclude and acc.ready(model=model):
                        return acc
                return None

        pool = Pool()
        calls = []

        def fake_open(account, body, timeout):
            calls.append(account.uid)
            raise P.ProviderQuota()

        class Handler(P.Handler):
            def __init__(self):
                self.path = "/v1/chat/completions"
                self.headers = {}
                self.status = None
                self.result = None

            def _model_precheck(self, *a, **k):
                return None

            def _effective_realm(self, model):
                return "cn"

            def _key_id_for_usage(self):
                return "fixture-key"

            def _json(self, status, obj):
                self.status, self.result = status, obj

        handler = Handler()
        payload = {"model": "glm-5.3", "stream": True,
                   "messages": [{"role": "user", "content": "all exhausted"}]}
        with mock.patch.object(P, "POOL", pool), \
                mock.patch.object(P, "_open_solo_chat", side_effect=fake_open), \
                mock.patch.object(P, "enforce_model_context"), \
                mock.patch.object(P, "record_error"), mock.patch.object(P, "log"):
            handler._handle_agent_solo(payload)
        self.assertEqual(calls, ["fixture-a", "fixture-b"])
        self.assertEqual(handler.status, 429)
        self.assertEqual(handler.result["error"]["code"], 4008)
        self.assertEqual(handler.result["error"]["type"], "quota_exceeded")
        self.assertFalse(first.ready())
        self.assertFalse(second.ready())


class Issue37DeviceBindingTests(unittest.TestCase):
    def test_cn_chat_device_shape_stable(self):
        import trae_fingerprint as fp
        dev, mid = fp.cn_chat_device("1000000000000001", "1000000000000002", "")
        self.assertRegex(dev, r"^[1-9][0-9]{14}$")
        self.assertRegex(mid, r"^[0-9a-f]{64}$")
        self.assertEqual((dev, mid), fp.cn_chat_device("1000000000000001", "1000000000000002", ""))
        dev2, mid2 = fp.cn_chat_device("1000000000000001", "1234567890123456", "a" * 32)
        self.assertRegex(dev2, r"^[1-9][0-9]{14}$")
        self.assertRegex(mid2, r"^[0-9a-f]{64}$")
        self.assertNotEqual(dev, dev2)

    def test_bound_proof_verifies_over_newline_message(self):
        priv, pub = C._new_device_key_pems()
        proof = C.build_cn_bound_proof(C.PATH_EXCHANGE_TOKEN_V3, "ono9krqynydwx5",
                                       "fixture-refresh", priv, timestamp=1700000000,
                                       nonce="abc123")
        self.assertEqual(proof["Timestamp"], 1700000000)
        self.assertEqual(proof["Nonce"], "abc123")
        raw = base64.b64decode(proof["Signature"])
        self.assertGreater(len(raw), 64)  # DER sequence, not P1363
        d = C.ec_private_key_from_pem(priv)
        point = C.p256_public_point(d)
        msg = "\n".join(["POST", C.PATH_EXCHANGE_TOKEN_V3, "ono9krqynydwx5",
                          "fixture-refresh", "1700000000", "abc123"]).encode()
        # Parse DER signature r,s and verify.
        tag, body, _ = C._der_tlv(raw, 0)
        self.assertEqual(tag, 0x30)
        items = C._der_children(body)
        r = int.from_bytes(items[0][1], "big")
        s = int.from_bytes(items[1][1], "big")
        self.assertTrue(C.p256_verify(point, msg, r, s))

    def test_bound_exchange_payload_and_persistence(self):
        priv, pub = C._new_device_key_pems()
        account = {"uid": "1000000000000001", "realm": "cn", "token": "old-access",
                   "refreshToken": "old-refresh", "source": "oauth",
                   "extra": {"device_id": "123456789012345", "machine_id": "b" * 64,
                             "privateKeyPEM": priv, "publicKeyPEM": pub}}
        seen = []

        class Resp:
            def __init__(self, payload):
                self.payload = payload

            def read(self):
                return json.dumps(self.payload).encode()

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def fake_open(req, timeout, proxy=None):
            seen.append((req.full_url, json.loads(req.data.decode())))
            return Resp({"Result": {"Token": "new-access", "RefreshToken": "new-refresh",
                                    "TokenExpireAt": int(time.time() * 1000) + 3600 * 1000}})

        with mock.patch.object(C, "_open", side_effect=fake_open), \
                mock.patch.object(C, "_hosts", return_value=["https://api.trae.example"]):
            fresh, errors = C._try_cn_bound_exchange(account, "old-refresh", timeout=5)
        self.assertIsNotNone(fresh, errors)
        self.assertTrue(fresh["deviceBound"])
        self.assertTrue(fresh["deviceProofUsed"])
        self.assertEqual(fresh["token"], "new-access")
        self.assertEqual(fresh["device_id"], "123456789012345")
        self.assertEqual(fresh["privateKeyPEM"], priv)
        self.assertEqual(len(seen), 1)
        url, body = seen[0]
        self.assertTrue(url.endswith(C.PATH_EXCHANGE_TOKEN_V3))
        self.assertIn("DeviceProof", body)
        self.assertIn("DeviceInfo", body)
        self.assertEqual(body["DeviceProof"]["Nonce"], body["DeviceProof"]["Nonce"])
        self.assertIsInstance(body["DeviceProof"]["Timestamp"], int)
        self.assertEqual(body["DeviceInfo"]["DevicePublicKey"], pub)

    def test_refresh_fallback_keeps_generated_device_material(self):
        account = {"uid": "9999999999999999", "realm": "cn", "token": "old-access",
                   "refreshToken": "old-refresh", "source": "desktop"}
        legacy = {"Result": {"Token": "legacy-access", "RefreshToken": "legacy-refresh",
                             "TokenExpireAt": int(time.time() * 1000) + 3600 * 1000}}
        with mock.patch.object(C, "_try_cn_bound_exchange", return_value=(None, ["bound rejected"])), \
                mock.patch.object(C, "_post_no_auth", return_value=legacy), \
                mock.patch.object(C, "_hosts", return_value=["https://api.trae.example"]):
            fresh = C._refresh_account_request(account, timeout=5)
        self.assertFalse(fresh["deviceBound"])
        self.assertEqual(fresh["token"], "legacy-access")
        self.assertRegex(fresh["device_id"], r"^[1-9][0-9]{14}$")
        self.assertRegex(fresh["machine_id"], r"^[0-9a-f]{64}$")
        self.assertIn("BEGIN EC PRIVATE KEY", fresh["privateKeyPEM"])
        self.assertIn("BEGIN PUBLIC KEY", fresh["publicKeyPEM"])

    def test_account_persists_device_binding_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            acc = A.Account({"uid": "1000000000000001", "realm": "cn", "token": "old",
                             "refresh_token": "old-refresh"}, directory=tmp)
            acc.save()
            norm = A.normalize_refresh_result({"token": "new", "refresh_token": "new-refresh",
                                               "device_id": "123456789012345",
                                               "machine_id": "c" * 64,
                                               "privateKeyPEM": "priv", "publicKeyPEM": "pub",
                                               "deviceBound": True, "deviceProofUsed": True})
            acc.apply_refresh_result(norm)
            with open(acc.path, encoding="utf-8") as fh:
                reloaded = A.Account(json.load(fh), directory=tmp)
            self.assertEqual(reloaded.token, "new")
            self.assertEqual(reloaded.extra["device_id"], "123456789012345")
            self.assertEqual(reloaded.extra["machine_id"], "c" * 64)
            self.assertEqual(reloaded.extra["privateKeyPEM"], "priv")
            self.assertEqual(reloaded.extra["publicKeyPEM"], "pub")
            self.assertTrue(reloaded.extra["deviceBound"])
            self.assertTrue(reloaded.extra["deviceProofUsed"])


class Issue28CreditDetailTests(unittest.TestCase):
    def test_credit_snapshot_and_pack_classification(self):
        snap = A.credit_snapshot(_entitlement())
        self.assertEqual(snap["unit"], "credit")
        self.assertAlmostEqual(snap["remain"], 581.96, places=2)
        self.assertAlmostEqual(snap["limit"], 850.0, places=2)
        self.assertAlmostEqual(snap["used"], 268.04, places=2)
        self.assertEqual(len(snap["packs"]), 3)  # non-credit plan row omitted
        active = [p for p in snap["packs"] if p["active"]]
        self.assertEqual(len(active), 2)  # exhausted pack is inactive
        self.assertEqual(snap["packs"][0]["kind"], "pack")
        self.assertEqual(snap["packs"][0]["name"], "每月登录赠送")
        self.assertEqual(snap["packs"][2]["status"], "exhausted")
        self.assertAlmostEqual(sum(p["remain"] for p in snap["composition"]), 331.96, places=2)

    def test_credits_grants_and_usage_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            acc = A.Account({"uid": "fixture-credit", "realm": "cn", "token": "tok",
                             "entitlement": _entitlement()}, directory=tmp)
            acc.usage_updated_at = int(time.time())
            class Pool:
                accounts = [acc]
                def get(self, uid):
                    return acc if uid == acc.uid else None
            with mock.patch.object(P, "POOL", Pool()), \
                    mock.patch.object(P, "USAGE_DIR", tmp), \
                    mock.patch.object(P, "account_label", return_value="Fixture"):
                grants = P.credits_grants()
                self.assertEqual(grants["count"], 3)
                self.assertEqual(grants["summary"]["active"], 2)
                self.assertAlmostEqual(grants["summary"]["remain"], 331.96, places=2)
                # Record two official balance deltas.
                old = P.account_credit_view(acc)
                P._record_credit_history(acc, old["used"], {"used": old["used"] + 12.5,
                                                             "unit": "credit"}, old["updated_at"])
                P._record_credit_history(acc, old["used"], {"used": old["used"] + 12.5,
                                                             "unit": "credit"}, old["updated_at"])
                P._record_credit_history(acc, 500, {"used": 100, "unit": "credit"}, old["updated_at"])
                usage = P.credits_usage_summary()
                self.assertEqual(len(usage["daily"]), 1)
                self.assertAlmostEqual(usage["daily"][0]["value"], 25.0, places=2)
                self.assertAlmostEqual(usage["total"], 268.04, places=2)
                self.assertEqual(usage["accounts"][0]["nickname"], "Fixture")

    def test_usd_entitlement_pack_is_marked_usd(self):
        ent = {"realm": "intl", "ent_usage": {
            "is_dollar_usage_billing": True,
            "user_entitlement_pack_list": [
                {"display_desc": "Free plan", "expire_time": int(time.time()) + 86400,
                 "entitlement_base_info": {"quota": {"basic_usage_limit": 1}},
                 "usage": {"basic_usage_amount": 0.25}}]}}
        snap = A.credit_snapshot(ent)
        self.assertEqual(snap["unit"], "usd")
        self.assertAlmostEqual(snap["remain"], 0.75, places=2)
        self.assertAlmostEqual(snap["used"], 0.25, places=2)


class Issue20V5Tests(unittest.TestCase):
    def test_v5_models_route_and_catalog_marks_available(self):
        self.assertEqual(P._routed_solo_key("minimax-m4"), "minimax-m4")
        self.assertEqual(P._routed_solo_key("MiniMax-M4"), "minimax-m4")
        self.assertTrue(P._v5_enabled("minimax-m4"))
        self.assertTrue(P._v5_enabled("glm-5.4"))
        self.assertFalse(P._v5_enabled("glm-5.3"))
        import trae_catalog as cat
        merged = cat._merge_dynamic("cn", [{"name": "minimax-m4", "status": True,
                                            "selectable": True, "display_name": "MiniMax-M4"}],
                                    "remote_models")
        row = next(x for x in merged if x["upstream_key"] == "minimax-m4")
        self.assertTrue(row["available"])
        self.assertFalse(row["catalog_only"])
        self.assertEqual(row["solo_transport"], "v5")
        self.assertTrue(row["transport_known"])

    def test_v5_usage_parsing_keeps_cache_aliases(self):
        usage, cached, reasoning = V._parse_token_usage_event({
            "prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110,
            "cache_read_input_tokens": 0, "prompt_tokens_details": {"cached_tokens": 64},
            "reasoning_tokens": 5})
        self.assertEqual(cached, 64)
        self.assertEqual(reasoning, 5)
        self.assertEqual(usage["prompt_tokens"], 100)

    def test_buffered_v5_chat_collects_text_and_usage(self):
        class Resp:
            def __init__(self):
                self.closed = False

            def __iter__(self):
                for line in (
                        b'event: output_text_delta\n',
                        b'data: {"delta":"hello v5"}\n',
                        b'\n',
                        b'event: token_usage\n',
                        b'data: {"prompt_tokens":12,"completion_tokens":3,"total_tokens":15,"cache_read_input_tokens":8}\n',
                        b'\n',
                        b'event: turn_completion\n',
                        b'data: {"finish_reason":"stop"}\n',
                        b'\n'):
                    yield line

            def close(self):
                self.closed = True

        resp = Resp()
        with tempfile.TemporaryDirectory() as tmp:
            acc = A.Account({"uid": "fixture-v5", "realm": "cn", "token": "tok"}, directory=tmp)
            with mock.patch.object(P, "_open_v5_chat", return_value=resp) as opened:
                result = P._trae_v5_chat(acc, {"model": "minimax-m4",
                                               "messages": [{"role": "user", "content": "hi"}]},
                                         "minimax-m4")
        self.assertEqual(result["content"], "hello v5")
        self.assertEqual(result["finish_reason"], "stop")
        self.assertEqual(result["usage"]["prompt_tokens_details"]["cached_tokens"], 8)
        self.assertTrue(resp.closed)
        self.assertTrue(opened.called)


class ContextReserveTests(unittest.TestCase):
    def test_native_clamps_reserve_but_legacy_rejects(self):
        payload = {"model": "deepseek-v4.1-flash-1214", "max_tokens": 32768,
                   "messages": [{"role": "user", "content": "x" * 1000}]}
        with mock.patch.object(P, "catalog_meta_for", return_value={}), \
                mock.patch.object(P.trae_settings, "model_context_tokens", return_value=1000):
            estimate = P.estimate_context_tokens({"messages": payload["messages"]})
            self.assertLess(estimate, 1000)
            with self.assertRaises(P.UpstreamStatus) as strict:
                P.enforce_model_context(payload, "deepseek-v4.1-flash-1214", "cn")
            self.assertEqual(strict.exception.status, 400)
            P.enforce_model_context(payload, "deepseek-v4.1-flash-1214", "cn", clamp_reserve=True)
            self.assertEqual(payload["max_tokens"], 1000 - estimate)
            self.assertLessEqual(P.estimate_context_tokens({"messages": payload["messages"]})
                                 + P.estimate_request_tokens(payload), 1000)

    def test_native_still_rejects_prompt_over_budget(self):
        payload = {"model": "deepseek-v4.1-flash-1214", "max_tokens": 32768,
                   "messages": [{"role": "user", "content": "x" * 10000}]}
        with mock.patch.object(P, "catalog_meta_for", return_value={}), \
                mock.patch.object(P.trae_settings, "model_context_tokens", return_value=1000):
            with self.assertRaises(P.UpstreamStatus) as strict:
                P.enforce_model_context(payload, "deepseek-v4.1-flash-1214", "cn", clamp_reserve=True)
            self.assertEqual(strict.exception.status, 400)
            self.assertIn("No messages were truncated", strict.exception.detail)

    def test_inline_base64_image_does_not_inflate_token_estimate(self):
        b64 = "A" * 400000
        payload = {"messages": [{"role": "user", "content": [
            {"type": "text", "text": "describe this screenshot"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
        ]}]}
        est = P.estimate_context_tokens(payload)
        self.assertLess(est, 2000)
        self.assertGreaterEqual(est, 1200)

    def test_ascii_estimate_uses_quarter_token_per_char(self):
        est = P.estimate_context_tokens({"messages": [{"role": "user", "content": "x" * 100000}]})
        self.assertGreaterEqual(est, 25000)
        self.assertLess(est, 26000)


class Issue39StickyConversationTests(unittest.TestCase):
    """agent-v3 answers 4011 forever for a conversation_id that got stuck upstream;
    the gateway must rotate the id once before cooling the account."""

    def test_to_desktop_dict_keeps_public_key(self):
        priv, pub = C._new_device_key_pems()
        acc = A.Account({"uid": "1000000000000001", "realm": "cn", "token": "t",
                         "refresh_token": "r",
                         "extra": {"privateKeyPEM": priv, "publicKeyPEM": pub,
                                   "device_id": "123456789012345", "machine_id": "a" * 64}})
        data = acc.to_desktop_dict()
        self.assertEqual(data.get("publicKeyPEM"), pub)
        self.assertEqual(data.get("privateKeyPEM"), priv)

    def test_cn_device_material_derives_public_key_from_private(self):
        priv, pub = C._new_device_key_pems()
        acc = {"uid": "1000000000000001", "realm": "cn", "source": "oauth", "token": "t",
               "extra": {"privateKeyPEM": priv, "device_id": "123456789012345",
                         "machine_id": "a" * 64}}
        mat = C._cn_device_material(acc)
        self.assertEqual(mat["publicKeyPEM"].strip(), pub.strip())
        self.assertEqual(mat["privateKeyPEM"].strip(), priv.strip())

    def test_cn_device_material_reads_deviceinfo_public_key(self):
        priv, pub = C._new_device_key_pems()
        acc = {"uid": "1000000000000001", "realm": "cn", "source": "oauth", "token": "t",
               "extra": {"privateKeyPEM": priv,
                         "deviceInfo": {"DevicePublicKey": pub, "DeviceID": "123456789012345"},
                         "device_id": "123456789012345", "machine_id": "a" * 64}}
        mat = C._cn_device_material(acc)
        self.assertEqual(mat["publicKeyPEM"].strip(), pub.strip())

    def test_agent_v3_4011_rotates_conversation_and_retries(self):
        calls = []

        def fake_once(account, payload, model_key, timeout=180,
                      session_scope="", explicit_session=None):
            calls.append(session_scope)
            if len(calls) == 1:
                raise P.ProviderRateLimit()
            return {"content": "OK", "finish_reason": "stop", "usage": {},
                    "tool_calls": []}

        payload = {"messages": [{"role": "user", "content": "rotate-me-once"}]}
        with mock.patch.object(P, "_trae_agent_v3_chat_once", side_effect=fake_once), \
                mock.patch.object(P, "log"):
            res = P._trae_agent_v3_chat({"uid": "1000000000000001", "realm": "cn", "token": "t"},
                                        payload, "deepseek-v4.1-flash-1214",
                                        session_scope="scope-x")
        self.assertEqual(res["content"], "OK")
        self.assertEqual(calls, ["scope-x", "scope-x"])
        key = P._agent_v3_conv_key("scope-x", None, payload)
        self.assertTrue(P._AGENT_V3_CONV_SALTS.get(key))

    def test_agent_v3_4011_twice_propagates(self):
        payload = {"messages": [{"role": "user", "content": "rotate-me-twice"}]}
        with mock.patch.object(P, "_trae_agent_v3_chat_once",
                               side_effect=P.ProviderRateLimit()), \
                mock.patch.object(P, "log"):
            with self.assertRaises(P.ProviderRateLimit):
                P._trae_agent_v3_chat({"uid": "1000000000000001", "realm": "cn", "token": "t"},
                                      payload, "deepseek-v4.1-flash-1214",
                                      session_scope="scope-y")

    def test_build_body_uses_rotated_scope(self):
        captured = {}

        def fake_build(account, payload, model_key, **kw):
            captured.update(kw)
            return {"conversation_id": kw.get("session_scope")}

        payload = {"messages": [{"role": "user", "content": "scope-rotation-body"}]}
        with mock.patch.object(P.trae_agent_v3, "build_task_body", side_effect=fake_build), \
                mock.patch.object(P, "_account_view", return_value={}), \
                mock.patch.object(P, "_agent_v3_effort", return_value=None):
            P._build_agent_v3_body("acc", payload, "deepseek-v4.1-flash-1214",
                                   session_scope="s1")
            self.assertEqual(captured["session_scope"], "s1")
            P._rotate_agent_v3_conversation("s1", None, payload)
            P._build_agent_v3_body("acc", payload, "deepseek-v4.1-flash-1214",
                                   session_scope="s1")
            self.assertTrue(captured["session_scope"].startswith("s1|conv="))
            self.assertNotEqual(captured["session_scope"], "s1")


class FlashTransportRoutingTests(unittest.TestCase):
    """DS flash transport split.

    deepseek-v4.1-flash rides v5/generate while v5 is on (one upstream
    conversation per session, MCP tools mounted). deepseek-v4.1-flash-1214
    also rides v5/generate (solo_agent_remote) with tool calls emulated
    through the text protocol; agent-v3 create_agent_task is no longer used.
    """

    FLASH = "deepseek-v4.1-flash"
    FLASH_1214 = "deepseek-v4.1-flash-1214"
    ALIAS_1214 = "DeepSeek-V4.1-Flash-1214"
    _KEYS = ("TRAE_V5_DISABLE", "TRAE_V5_ENABLED", "TRAE_AGENT_V3_DISABLE")

    def setUp(self):
        self._saved = {k: os.environ.get(k) for k in self._KEYS}
        for k in self._KEYS:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def test_flash_prefers_v5(self):
        for name in (self.FLASH, self.FLASH + "-solo"):
            with self.subTest(model=name):
                self.assertTrue(P._v5_enabled(name))
                self.assertFalse(P._agent_v3_enabled(name))

    def test_flash_v5_off_uses_neither_native_transport(self):
        os.environ["TRAE_V5_DISABLE"] = "1"
        self.assertFalse(P._v5_enabled(self.FLASH))
        self.assertFalse(P._agent_v3_enabled(self.FLASH))

    def test_flash_1214_prefers_v5(self):
        for v5_off in (None, "1"):
            if v5_off:
                os.environ["TRAE_V5_DISABLE"] = v5_off
            for name in (self.FLASH_1214, self.ALIAS_1214):
                with self.subTest(model=name, v5_off=v5_off):
                    self.assertEqual(P._v5_enabled(name), not v5_off)
                    self.assertFalse(P._agent_v3_enabled(name))

    def _solo_chat(self, model):
        payload = {"model": model, "messages": [{"role": "user", "content": "hi"}]}
        with mock.patch.object(P.trae_accounts, "ensure_personal_account"), \
                mock.patch.object(P, "_trae_v5_chat",
                                  return_value={"content": "v5", "finish_reason": "stop",
                                                "usage": {}, "tool_calls": []}) as v5_chat, \
                mock.patch.object(P, "_trae_agent_v3_chat",
                                  return_value={"content": "v3", "finish_reason": "stop",
                                                "usage": {}, "tool_calls": []}) as v3_chat:
            res = P.trae_solo_chat({"uid": "fixture-flash", "realm": "cn", "token": "t"}, payload)
        return res, v5_chat, v3_chat

    def test_flash_uses_v5_transport_by_default(self):
        res, v5_chat, v3_chat = self._solo_chat(self.FLASH)
        self.assertEqual(res["content"], "v5")
        self.assertEqual(v5_chat.call_count, 1)
        self.assertEqual(v5_chat.call_args[0][2], self.FLASH)
        self.assertEqual(v3_chat.call_count, 0)

    def test_flash_1214_uses_v5_transport(self):
        res, v5_chat, v3_chat = self._solo_chat(self.ALIAS_1214)
        self.assertEqual(res["content"], "v5")
        self.assertEqual(v5_chat.call_count, 1)
        self.assertEqual(v5_chat.call_args[0][2], self.FLASH_1214)
        self.assertEqual(v3_chat.call_count, 0)


class Flash1214EmuToolTests(unittest.TestCase):
    """deepseek-v4.1-flash-1214 on v5: client tools emulated through the text protocol."""

    FLASH_1214 = "deepseek-v4.1-flash-1214"
    TOOLS = [{"type": "function", "function": {
        "name": "get_weather", "description": "Weather lookup",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}}]

    def test_parser_streams_content_and_calls_across_split_tags(self):
        parser = V.EmuToolCallParser()
        emitted = []
        for chunk in ("Checking now.\n<tool", "_call>\n{\"name\": \"get_weather\", ",
                      "\"arguments\": {\"city\": \"Beijing\"}}\n</tool", "_call>\nDone."):
            emitted.append(parser.feed(chunk))
        self.assertEqual("".join(emitted), "Checking now.\n\nDone.")
        self.assertEqual(parser.flush(), "")
        self.assertEqual(parser.calls, [("get_weather", '{"city": "Beijing"}')])

    def test_parser_handles_fences_and_unterminated_call(self):
        parser = V.EmuToolCallParser()
        out = parser.feed("```xml\n<tool_call>\n{\"name\": \"a\", \"arguments\": {}}\n</tool_call>\n```\ntail")
        self.assertEqual(out, "tail")
        self.assertEqual(parser.flush(), "")
        self.assertEqual(parser.calls, [("a", "{}")])

        parser = V.EmuToolCallParser()
        self.assertEqual(parser.feed('<tool_call>\n{"name": "b", "arguments": {"x": 1'), "")
        self.assertEqual(parser.flush(), "")
        # Truncated JSON stays raw so the tail rejects it like a native broken call.
        self.assertEqual(parser.calls, [("", '{"name": "b", "arguments": {"x": 1')])

        parser = V.EmuToolCallParser()
        self.assertEqual(parser.feed("<tool_call>not json</tool_call>"), "")
        self.assertEqual(parser.calls, [("", "not json")])

    def test_fresh_request_omits_capabilities_and_declares_text_tools(self):
        payload = {"model": self.FLASH_1214, "tools": self.TOOLS,
                   "messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]}
        body, state, f2o, meta = V.build_v5_request(
            SimpleNamespace(uid="u1"), payload, self.FLASH_1214, store=V.V5SessionStore(),
            force_fresh=True, agent_type_override="solo_agent_remote")
        self.assertNotIn("capabilities", body["run_context"])
        rules = body["run_context"]["base_render_context"]["raw_rules"]
        self.assertEqual([r["file_path"] for r in rules], ["SYSTEM_INSTRUCTIONS.md", "CLIENT_TOOLS.md"])
        self.assertIn('"name": "get_weather"', rules[1]["content"])
        self.assertTrue(meta["emu_tools"])
        self.assertTrue(state.emu_tools)
        self.assertEqual((f2o, state.full_to_orig), ({}, {}))

    def test_tool_results_continuation_uses_tool_result_user_turn(self):
        store = V.V5SessionStore()
        state = V.V5SessionState("k", "conv")
        state.context_id = "ctx1"
        state.history_id_list = ["h1"]
        state.emu_tools = True
        state.pending_tool_calls = {"call_a": "get_weather"}
        store.put(state)
        payload = {"model": self.FLASH_1214, "tools": self.TOOLS, "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "call_a", "type": "function",
                                                                     "function": {"name": "get_weather", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "call_a", "content": "21C"},
        ]}
        body, got_state, _f2o, meta = V.build_v5_request(
            SimpleNamespace(uid="u1"), payload, self.FLASH_1214, store=store)
        self.assertIs(got_state, state)
        self.assertEqual(meta["mode"], "tool_results")
        self.assertTrue(meta["emu_tools"])
        self.assertNotIn("tool_results", body["input"])
        text = body["input"]["user_message"]["messages"][0]["text_content"]
        self.assertEqual(text, 'Tool results:\n<tool_result tool="get_weather">\n21C\n</tool_result>')

    def test_stream_text_tool_calls_are_emitted_as_tool_calls(self):
        state = V.V5SessionState("k", "conv")
        state.context_id = "ctx1"
        state.history_id_list = ["h1"]
        store = V.V5SessionStore()
        text = '<tool_call>\n{"name": "get_weather", "arguments": {"city": "Paris"}}\n</tool_call>'
        lines = [
            "event: output_text_delta",
            "data: %s" % json.dumps({"delta": text[:20]}),
            "event: output_text_delta",
            "data: %s" % json.dumps({"delta": text[20:]}),
            "event: request_completion",
            'data: {"finish_reason": "stop"}',
        ]
        class FakeResp:
            def __init__(self):
                self.state = state
                self.store = store
                self.full_to_orig = {}
                self.turn_count = 2
                self.account = None
                self.emu_tools = True

            def __iter__(self):
                return iter(l.encode() for l in lines)

        frames = list(V.iter_v5_deltas(FakeResp()))
        calls = [d for d, _f, _u in frames if d.get("tool_calls")]
        self.assertEqual(len(calls), 1)
        call = calls[0]["tool_calls"][0]
        self.assertEqual(call["function"]["name"], "get_weather")
        self.assertEqual(json.loads(call["function"]["arguments"]), {"city": "Paris"})
        self.assertEqual(state.pending_tool_calls, {call["id"]: "get_weather"})
        self.assertEqual([f for _d, f, _u in frames if f], ["tool_calls"])

    @staticmethod
    def _sse(event, obj):
        return ["event: %s" % event, "data: %s" % json.dumps(obj)]

    def _emu_resp(self, lines, retries=0):
        state = V.V5SessionState("k", "conv")
        state.context_id = "ctx1"
        state.history_id_list = ["h1"]
        state.emu_tools = True
        store = V.V5SessionStore()
        store.put(state)

        class Raw:
            def __init__(self, ls):
                self.ls = ls

            def __iter__(self):
                flat = [line for item in self.ls for line in (item if isinstance(item, list) else [item])]
                return iter(line.encode() for line in flat)

            def close(self):
                pass

        resp = V.V5StreamResponse(Raw(lines), state, {}, 2, store=store,
                                  account=SimpleNamespace(uid="u1"), emu_tools=True)
        resp._emu_retries = retries
        resp._internal_hops = 2
        return resp, Raw

    def test_native_loader_slot_is_corrected_not_leaked_as_tool_call(self):
        native = [
            self._sse("tool_call_delta", {"tool_call_id": "tc1", "index": 0,
                                          "tool_name": "ToolSearch", "arguments": {"query": "weather"}}),
            self._sse("request_completion", {"finish_reason": "tool_calls"}),
        ]
        recovered = [
            self._sse("output_text_delta", {"delta":
                      '<tool_call>\n{"name": "get_weather", "arguments": {"city": "Oslo"}}\n</tool_call>'}),
            self._sse("request_completion", {"finish_reason": "stop"}),
        ]
        resp, Raw = self._emu_resp(native)
        with mock.patch.object(V, "_open_v5_corrective_continuation",
                               return_value=Raw(recovered)) as cont:
            frames = list(V.iter_v5_deltas(resp))
        calls = [c for d, _f, _u in frames for c in d.get("tool_calls") or []]
        self.assertEqual([c["function"]["name"] for c in calls], ["get_weather"])
        self.assertEqual(json.loads(calls[0]["function"]["arguments"]), {"city": "Oslo"})
        message = cont.call_args.kwargs["message"]
        self.assertIn("ToolSearch", message)
        self.assertIn("<tool_call>", message)

    def test_native_loader_slot_fails_loudly_once_retries_are_spent(self):
        native = [
            self._sse("tool_call_delta", {"tool_call_id": "tc1", "index": 0,
                                          "tool_name": "DeferExecuteTool", "arguments": {}}),
            self._sse("request_completion", {"finish_reason": "tool_calls"}),
        ]
        resp, _Raw = self._emu_resp(native, retries=2)
        with self.assertRaises(RuntimeError) as ctx:
            list(V.iter_v5_deltas(resp))
        self.assertIn("DeferExecuteTool", str(ctx.exception))

    @staticmethod
    def _err_5300001(message):
        return ["event: error", "data: %s" % json.dumps({"code": 5300001, "message": message})]

    def _plain_v5_resp(self, lines, key="k"):
        class Raw:
            def __iter__(self):
                return iter(line.encode() for line in lines)

            def close(self):
                pass

        state = V.V5SessionState(key, "conv")
        state.context_id = "ctx-%s" % key
        state.history_id_list = ["h-%s" % key]
        store = V.V5SessionStore()
        store.put(state)
        resp = V.V5StreamResponse(Raw(), state, {}, 2, store=store,
                                  account=SimpleNamespace(uid="u1"))
        return resp, state, store

    def test_5300001_before_content_replays_on_fresh_conversation(self):
        failing = self._err_5300001(
            "tool source assistant must be the final message of the history window")
        replayed = [
            "event: output_text_delta",
            'data: {"delta": "recovered"}',
            "event: request_completion",
            'data: {"finish_reason": "stop"}',
        ]
        fresh_resp, _fresh_state, _fresh_store = self._plain_v5_resp(replayed, key="fresh")
        resp, state, store = self._plain_v5_resp(failing, key="stale")
        reopen_calls = []

        def reopen():
            reopen_calls.append(1)
            return fresh_resp

        resp.reopen_fresh = reopen
        frames = list(V.iter_v5_deltas(resp))
        self.assertEqual(reopen_calls, [1])
        self.assertIsNone(resp.reopen_fresh)
        self.assertIsNone(store.get(state.key))
        self.assertEqual(
            "".join(d["content"] for d, _f, _u in frames if d.get("content")), "recovered")
        self.assertEqual([f for _d, f, _u in frames if f], ["stop"])

    def test_5300001_after_content_is_not_replayed(self):
        lines = [
            "event: output_text_delta",
            'data: {"delta": "partial"}',
        ] + self._err_5300001("incomplete model tool arguments")
        resp, _state, _store = self._plain_v5_resp(lines)
        reopen = mock.Mock()
        resp.reopen_fresh = reopen
        with self.assertRaises(RuntimeError) as ctx:
            list(V.iter_v5_deltas(resp))
        self.assertIn("5300001", str(ctx.exception))
        reopen.assert_not_called()

    def test_5300001_replay_is_one_shot(self):
        failing = self._err_5300001("incomplete model tool arguments")
        fresh_resp, _fresh_state, _fresh_store = self._plain_v5_resp(failing, key="fresh")
        resp, _state, _store = self._plain_v5_resp(failing, key="stale")
        resp.reopen_fresh = lambda: fresh_resp
        with self.assertRaises(RuntimeError) as ctx:
            list(V.iter_v5_deltas(resp))
        self.assertIn("5300001", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
