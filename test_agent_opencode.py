# -*- coding: utf-8 -*-
"""OpenCode provider registration uses the object-keyed models map."""
import json
import os
import tempfile
import unittest

import trae_agents as A


class OpenCodeConfig(unittest.TestCase):
    def apply(self, models):
        with tempfile.TemporaryDirectory(prefix="opencode-") as tmp:
            path = os.path.join(tmp, "opencode.json")
            ctx = {"base_url_v1": "http://127.0.0.1:8791/v1", "api_key": "sk-fixture",
                   "models": models}
            written = A._apply_opencode({"config": path}, ctx)
            # The applier returns {path: rendered json text}; the caller writes it.
            return json.loads(written[path])

    def provider(self, doc):
        return doc["provider"][A.PROVIDER_ID]

    def test_models_are_keyed_by_id_with_limits(self):
        doc = self.apply([
            {"id": "glm-5.3", "name": "GLM-5.3", "context_window": 200000, "max_output": 32000},
            {"id": "kimi-k3"},
            {"name": "no id"},
        ])
        provider = self.provider(doc)
        self.assertEqual(provider["npm"], "@ai-sdk/openai-compatible")
        self.assertEqual(provider["options"]["baseURL"], "http://127.0.0.1:8791/v1")
        self.assertIsInstance(provider["models"], dict)
        self.assertEqual(sorted(provider["models"]), ["glm-5.3", "kimi-k3"])
        self.assertEqual(provider["models"]["glm-5.3"],
                         {"name": "GLM-5.3", "limit": {"context": 200000, "output": 32000}})
        self.assertEqual(provider["models"]["kimi-k3"], {"name": "kimi-k3"})

    def test_existing_config_is_preserved(self):
        with tempfile.TemporaryDirectory(prefix="opencode-") as tmp:
            path = os.path.join(tmp, "opencode.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump({"theme": "dark", "provider": {"other": {"models": {"x": {}}}}},
                          handle)
            ctx = {"base_url_v1": "http://127.0.0.1:8791/v1", "api_key": "sk-fixture",
                   "models": [{"id": "glm-5.3"}]}
            written = A._apply_opencode({"config": path}, ctx)
            doc = json.loads(written[path])
        self.assertEqual(doc["theme"], "dark")
        self.assertIn("other", doc["provider"])
        self.assertIn("glm-5.3", self.provider(doc)["models"])


if __name__ == "__main__":
    unittest.main()
