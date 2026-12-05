"""PR #18 regression fixtures. No real accounts, sockets or remote requests."""
from io import BytesIO
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib import error, request

import trae_catalog as catalog
import trae_client as client
import trae_proxy as proxy


def envelope(*groups):
    return json.dumps({"code": 0, "data": {"list": [
        {"function": group, "models": models} for group, models in groups
    ]}}).encode()


class CatalogTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(catalog.reload)
        self.account = {"realm": "cn", "uid": "fixture", "token": "dummy-token"}

    def test_official_origin_and_account_realm(self):
        fake = dict(self.account, coreHost="https://untrusted.invalid", core_host="http://other.invalid")
        with patch.object(client, "_open_catalog", return_value=BytesIO(
                envelope(("chat_v3", [{"name": "fixture"}])))) as opened:
            self.assertEqual(client.fetch_remote_models(fake, "cn")[0]["name"], "fixture")
            req = opened.call_args.args[0]
            self.assertEqual(req.host, "trae-api-cn.mchost.guru")
            self.assertEqual(req.get_header("Authorization"), "Cloud-IDE-JWT dummy-token")
            with self.assertRaises(client.UpstreamError):
                client.fetch_remote_models(fake, "intl")
            self.assertEqual(opened.call_count, 1)

    def test_actual_urllib_policy_never_follows_redirect(self):
        seen = []

        class SyntheticHTTPS(request.BaseHandler):
            handler_order = 10

            def https_open(self, req):
                seen.append(req)
                response = request.addinfourl(BytesIO(b""),
                    {"Location": "https://redirect.invalid/"}, req.full_url, 307)
                response.msg = "fixture redirect"
                return response

        real_build = request.build_opener
        def synthetic_build(*handlers):
            return real_build(*handlers, SyntheticHTTPS())

        with patch.object(request, "build_opener", side_effect=synthetic_build), \
                patch.object(client, "_proxy_map", return_value={}):
            with self.assertRaises(client.UpstreamError) as exc:
                client.fetch_remote_models(self.account, "cn")
        self.assertEqual(exc.exception.status, 307)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].host, "trae-api-cn.mchost.guru")

    def test_intl_route_fallback_has_requested_group_priority(self):
        account = dict(self.account, realm="intl")
        first = error.HTTPError("unused", 404, "missing", {}, None)
        second = BytesIO(envelope(("builder", [{"name": "key", "display_name": "builder"}]),
                                  ("chat_v3", [{"name": "key", "display_name": "chat"}])))
        with patch.object(client, "_open_catalog", side_effect=[first, second]) as opened:
            rows = client.fetch_remote_models(account, "intl")
        self.assertEqual(rows[0]["functions"], ["chat_v3", "builder"])
        self.assertEqual(rows[0]["display_name"], "chat")
        self.assertEqual([c.args[0].host for c in opened.call_args_list],
                         ["core-normal.traeapi.us", "core-normal.trae.ai"])

    def test_malformed_group_falls_back_same_realm_without_echo(self):
        payload = envelope(("chat_v3", [{"name": "fixture"}]), ("builder", "secret fixture"))
        with patch.object(client, "_open_catalog", return_value=BytesIO(payload)):
            got, source = catalog.available_models("cn", self.account, with_source=True)
        self.assertTrue(source.startswith("snapshot:"))
        self.assertEqual({r["upstream_key"] for r in got}, catalog.realm_keys("cn"))
        self.assertNotIn("secret", source)

    def test_partial_list_does_not_hide_known_or_route_new_model(self):
        known = "kimi-k3"
        unchanged = "glm-5.3"
        unknown = "fixture-never-a-route"
        before = catalog.auto_realm_for_model(unknown, "intl")
        rows, source = catalog.available_models("cn", fetcher=lambda *_: [
            {"name": known, "status": True, "selectable": False, "display_name": "changed",
             "context_window_tokens": {"dev": 42000}, "features": "{bad"},
            {"name": unknown, "status": True, "selectable": True,
             "custom_config": {"token": "sensitive"}, "features": {"secret": "sensitive"}},
        ], with_source=True)
        by_key = {r["upstream_key"]: r for r in rows}
        self.assertEqual(source, "dynamic")
        self.assertFalse(by_key[known]["available"])
        self.assertEqual(by_key[known]["context_window"], 42000)
        self.assertTrue(by_key[unchanged]["available"])
        self.assertFalse(by_key[unknown]["available"])
        self.assertTrue(by_key[unknown]["catalog_only"])
        self.assertNotIn("sensitive", json.dumps(by_key[unknown]))
        self.assertEqual(catalog.auto_realm_for_model(unknown, "intl"), before)
        self.assertEqual(catalog.resolve_upstream_key("changed", "cn"), "changed")
        self.assertNotEqual(by_key[known]["display_name"], "changed")

    def test_account_objects_and_credential_rotation_do_not_share_cache(self):
        # Same user ID, two credential/device scopes with different eligibility.
        a = SimpleNamespace(**self.account)
        b = SimpleNamespace(**dict(self.account, token="dummy-token-b"))
        def upstream(account, _realm):
            return [{"name": "kimi-k3", "status": True, "selectable": account is a}]
        with patch.object(client, "fetch_remote_models", side_effect=upstream) as remote:
            get = lambda acc: next(r for r in catalog.available_models("cn", acc) if r["key"] == "kimi-k3")
            self.assertTrue(get(a)["available"])
            self.assertFalse(get(b)["available"])
            get(a)["thinking"]["options"].append("fixture-mutation")
            self.assertNotIn("fixture-mutation", get(a)["thinking"]["options"])
            self.assertEqual(remote.call_count, 2)
            a.token = "rotated-dummy"
            self.assertTrue(get(a)["available"])
            self.assertEqual(remote.call_count, 3)

    def test_public_baseline_and_merge_prefer_ready_duplicate(self):
        with patch.object(client, "fetch_remote_models", side_effect=AssertionError) as remote:
            self.assertTrue(proxy.fetch_models("cn"))
            self.assertTrue(proxy.fetch_models("intl"))
            remote.assert_not_called()
        rows = [{"id": "same", "owned_by": "trae", "upstream_key": "x", "realm": r,
                 "available": ready} for r, ready in (("cn", False), ("intl", True))]
        self.assertEqual(proxy.dedupe_model_entries(rows), rows[1:])


if __name__ == "__main__":
    unittest.main()
