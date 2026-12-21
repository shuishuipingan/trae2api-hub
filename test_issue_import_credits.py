# -*- coding: utf-8 -*-
"""Importing accounts warms their credit snapshot (issue #25, items 2 and 3)."""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import trae_accounts as A
import trae_proxy as P


def _row(uid, token=None):
    return {"uid": uid, "token": token or ("fixture-token-" + uid),
            "refresh_token": "fixture-refresh-" + uid, "realm": "cn"}


def _entitlement(total, consumed):
    return {"ent_usage": {"usage_summary": {
        "total_amount": total, "consumed_amount": consumed}}}


class ImportRowsReport(unittest.TestCase):
    def test_reports_only_added_and_updated_uids(self):
        with tempfile.TemporaryDirectory() as root:
            pool = A.AccountPool(directory=root, log=lambda *a, **k: None)
            report = pool.import_rows([_row("u-add"), _row("u-keep")], realm="cn")
            self.assertEqual(report["imported"], 2)
            self.assertEqual(report["uids"], ["u-add", "u-keep"])
            report = pool.import_rows([_row("u-add"), _row("u-new")], realm="cn")
            self.assertEqual((report["imported"], report["updated"],
                              report["skipped"]), (1, 0, 1))
            self.assertEqual(report["uids"], ["u-new"])
            report = pool.import_rows([_row("u-add")], realm="cn", overwrite=True)
            self.assertEqual((report["imported"], report["updated"],
                              report["skipped"]), (0, 1, 0))
            self.assertEqual(report["uids"], ["u-add"])

    def test_error_report_keeps_the_same_shape(self):
        with tempfile.TemporaryDirectory() as root:
            pool = A.AccountPool(directory=root, log=lambda *a, **k: None)
            report = pool.import_rows([{"uid": "no-token"}], realm="cn")
            self.assertEqual(report["imported"], 0)
            self.assertTrue(report["errors"])
            self.assertEqual(report["uids"], [])


class ImportCreditRefresh(unittest.TestCase):
    def test_refresh_helper_fetches_and_persists_only_refreshable(self):
        with tempfile.TemporaryDirectory() as root:
            pool = A.AccountPool(directory=root, log=lambda *a, **k: None)
            pool.import_rows([_row("u-one"), _row("u-disabled"), _row("u-two")],
                             realm="cn")
            pool.get("u-disabled").enabled = False
            calls = []

            def fake_fetch(account):
                calls.append(account.uid)
                account.entitlement = _entitlement(2700.0, 410.25)
                return {"ok": True, "errors": []}

            with patch.object(P, "account_fetch_credits", fake_fetch), \
                    patch.object(P, "account_fetch_plan", lambda a: {}), \
                    patch.object(P, "log"):
                refreshed = P.refresh_imported_account_credits(
                    ["u-one", "u-disabled", "u-missing", "u-two", "u-one"], pool=pool)
            self.assertEqual(refreshed, ["u-one", "u-two"])
            self.assertEqual(calls, ["u-one", "u-two"])
            with open(os.path.join(root, "u-one.json"), encoding="utf-8") as handle:
                doc = json.load(handle)
            self.assertEqual(
                doc["entitlement"]["ent_usage"]["usage_summary"]["total_amount"], 2700.0)
            credits = pool.get("u-one").public()["credits"]
            self.assertEqual(credits["limit"], 2700.0)
            self.assertEqual(credits["total"], 2700.0)
            self.assertEqual(credits["remain"], 2289.75)
            self.assertEqual(credits["used"], 410.25)

    def handler(self):
        handler = P.Handler.__new__(P.Handler)
        handler.key_entry = None
        handler.path = "/accounts/import"
        handler.result = None
        handler._json = lambda code, obj: setattr(handler, "result", (code, obj))
        handler._error = lambda code, message, err_type="server_error": \
            setattr(handler, "result", (code, {"error": message}))
        return handler

    def test_import_endpoint_returns_refreshed_credits(self):
        with tempfile.TemporaryDirectory() as root:
            pool = A.AccountPool(directory=root, log=lambda *a, **k: None)

            def fake_fetch(account):
                account.entitlement = _entitlement(2200.0, 33.09)
                return {"ok": True, "errors": []}

            handler = self.handler()
            with patch.object(P, "POOL", pool), \
                    patch.object(P, "account_fetch_credits", fake_fetch), \
                    patch.object(P, "account_fetch_plan", lambda a: {}), \
                    patch.object(P, "log"):
                handler._handle_accounts("/accounts/import", {"data": {"accounts": [_row("u-imp")]}})
            code, body = handler.result
            self.assertEqual(code, 200)
            self.assertEqual(body["creditsRefreshed"], ["u-imp"])
            row = next(r for r in body["accounts"] if r.get("uidTail") == "u-imp"[-4:])
            self.assertEqual(row["credits"]["total"], 2200.0)
            self.assertEqual(row["credits"]["remain"], 2166.91)

    def test_import_endpoint_survives_a_failing_credit_fetch(self):
        with tempfile.TemporaryDirectory() as root:
            pool = A.AccountPool(directory=root, log=lambda *a, **k: None)
            logs = []
            handler = self.handler()
            with patch.object(P, "POOL", pool), \
                    patch.object(P, "account_fetch_credits",
                                 side_effect=RuntimeError("upstream down")), \
                    patch.object(P, "account_fetch_plan", lambda a: {}), \
                    patch.object(P, "log",
                                 lambda message, **kw: logs.append((message, kw))):
                handler._handle_accounts("/accounts/import", {"data": {"accounts": [_row("u-fail")]}})
            code, body = handler.result
            self.assertEqual(code, 200)
            self.assertEqual(body["result"]["imported"], 1)
            self.assertEqual(body["creditsRefreshed"], [])
            self.assertIn("u-fail", pool.accounts[0].uid)
            self.assertTrue(any("import credit fetch failed" in m for m, _ in logs))


def _jwt(payload):
    import base64
    def part(obj):
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return part({"alg": "HS256", "typ": "JWT"}) + "." + part(payload) + ".sig"


class ImportUidFromToken(unittest.TestCase):
    def test_workbuddy_export_without_uid_uses_the_token_account_id(self):
        token = _jwt({"data": {"id": "2811869198562643", "source": "refresh_token"}})
        row = {"name": "账号618", "token": token, "refreshToken": "rt-fixture",
               "cookies": []}
        parsed = A.normalise_import_row(row, realm="cn")
        self.assertEqual(parsed["uid"], "2811869198562643")
        self.assertEqual(parsed["refresh_token"], "rt-fixture")

    def test_explicit_uid_still_wins(self):
        token = _jwt({"data": {"id": "2811869198562643"}})
        parsed = A.normalise_import_row({"uid": "explicit-uid", "token": token})
        self.assertEqual(parsed["uid"], "explicit-uid")

    def test_unreadable_or_unusual_tokens_fall_back_to_the_hash_uid(self):
        import hashlib
        for token in ("opaque-token", "a.@@@.c", _jwt({"data": {}}),
                      _jwt({"data": {"id": "../../escape"}})):
            with self.subTest(token=token[:24]):
                parsed = A.normalise_import_row({"token": token}, realm="cn")
                self.assertEqual(parsed["uid"], "import-" + hashlib.sha256(
                    token.encode("utf-8")).hexdigest()[:20])


if __name__ == "__main__":
    unittest.main()
