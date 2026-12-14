# -*- coding: utf-8 -*-
"""Session affinity must stay inside one API key: no cross-key account pinning."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import trae_proxy as P


MESSAGES = [{"role": "user", "content": "hi"}]
PAYLOAD = {"model": "kimi-k3", "messages": MESSAGES}


class _Account(SimpleNamespace):
    def note_success(self, model=None):
        pass

    def note_error(self, *args, **kwargs):
        pass


class _Pool:
    """Records the affinity key open_upstream actually hands to the pool."""

    def __init__(self):
        self.keys = []
        self.affinity = P.trae_accounts.SessionAffinity()

    def count_ready(self, realm, model=None):
        return 1

    def pick_for_session(self, realm, session_key, exclude, model):
        self.keys.append(session_key)
        return _Account(uid="fixture", realm="cn", token="t")

    def guard(self, *args, **kwargs):
        return (True, "", "")


class SessionAffinityScope(unittest.TestCase):
    def setUp(self):
        self.pool = _Pool()
        stack = patch.multiple(
            P, POOL=self.pool, pool_guard=lambda *a, **k: (True, "", ""),
            _realm_ready_total=lambda *a, **k: 1,
            build_trae_body=lambda *a, **k: {"messages": MESSAGES},
            trae_open_chat=lambda *a, **k: SimpleNamespace(close=lambda: None),
            trae_hold_slot=lambda account, resp: resp,
            detect_model_realm=lambda model: "cn",
            fallback_realm_by_accounts=lambda realm, model: realm,
            trae_catalog=SimpleNamespace(resolve_upstream_key=lambda m, realm=None: m))
        stack.start()
        self.addCleanup(stack.stop)

    def open(self, **kwargs):
        resp, account, _ = P.open_upstream(dict(PAYLOAD), target_realm="cn", **kwargs)
        return self.pool.keys[-1]

    def test_explicit_session_id_is_scoped_per_api_key(self):
        a = self.open(session_key="shared", session_scope=("raw", "key-a"))
        b = self.open(session_key="shared", session_scope=("raw", "key-b"))
        again = self.open(session_key="shared", session_scope=("raw", "key-a"))
        self.assertEqual(a, (("raw", "key-a"), "shared"))
        self.assertEqual(b, (("raw", "key-b"), "shared"))
        self.assertEqual(again, a)
        self.assertNotEqual(a, b)

    def test_derived_prefix_key_is_scoped_per_api_key(self):
        with patch.object(P, "AFFINITY_BY_PREFIX", True):
            first = self.open(session_scope=("raw", "key-a"))
            other = self.open(session_scope=("raw", "key-b"))
            unscoped = self.open()
        self.assertTrue(first[0] == ("raw", "key-a") and first[1].startswith("pfx-"), first)
        self.assertEqual(other[1], first[1])
        self.assertNotEqual(other, first)
        self.assertTrue(unscoped.startswith("pfx-"), unscoped)

    def test_handler_helpers_namespace_by_key_id(self):
        handler = P.Handler.__new__(P.Handler)
        handler.key_entry = {"id": "key-a"}
        self.assertEqual(handler._session_scope(), ("raw", "key-a"))
        self.assertEqual(handler._scoped_session_key(" s "), (("raw", "key-a"), "s"))
        handler.key_entry = {"id": "key-b"}
        self.assertEqual(handler._scoped_session_key("s"), (("raw", "key-b"), "s"))
        handler.key_entry = None
        self.assertEqual(handler._scoped_session_key("s"), (("raw", ""), "s"))
        self.assertIsNone(handler._scoped_session_key(None))
        self.assertIsNone(handler._scoped_session_key(""))


if __name__ == "__main__":
    unittest.main()
