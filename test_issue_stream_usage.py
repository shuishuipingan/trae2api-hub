# -*- coding: utf-8 -*-
"""SOLO usage on the wire: real gateway and parser, synthetic provider SSE."""
import json
import unittest
from unittest.mock import patch

import trae_proxy as P
import test_issue_solo_groups as fixture


class SoloStreamUsage(unittest.TestCase):
    def setUp(self):
        # Reuse the real loopback server and capture only the transport boundary.
        self.http = fixture.SoloHTTP("runTest")
        self.addCleanup(self.http.doCleanups)
        self.http.setUp()

    def wire(self, path, model):
        status, body = self.http.post(path, model, stream=True)
        self.assertEqual(status, 200, body)
        data = [line.removeprefix("data: ") for line in body.splitlines()
                if line.startswith("data: ")]
        self.assertEqual(data[-1], "[DONE]")
        return [json.loads(item) for item in data[:-1]]

    def test_usage_is_final_chunk_with_same_identity_and_nonstream_totals(self):
        for path in ("/v1/chat/completions", "/v1/agent/chat"):
            for model, key, group in (("glm-5.3", "glm-5.3", fixture.WORK),
                                      ("Seed-Code", fixture.SEED, fixture.AGENT)):
                with self.subTest(path=path, model=model):
                    status, body = self.http.post(path, model)
                    self.assertEqual(status, 200, body)
                    frames = self.wire(path, model)
                    self.http.assert_request(key, group)
                    # Incremental streaming may emit any number of delta frames;
                    # the contract is the tail: finish chunk, then usage chunk.
                    usage, finish, delta = frames[-1], frames[-2], frames[0]
                    self.assertEqual(usage["choices"], [])
                    self.assertEqual(usage["usage"], fixture.USAGE)
                    self.assertEqual(usage["usage"], json.loads(body)["usage"])
                    self.assertEqual(finish["choices"][0]["finish_reason"], "stop")
                    self.assertNotIn("usage", finish)
                    for field in ("id", "object", "model", "created"):
                        self.assertEqual(delta[field], finish[field])
                        self.assertEqual(finish[field], usage[field])

    def test_missing_usage_does_not_create_a_synthetic_frame(self):
        self.http.frames = (b'data:{"response":"fixture","finish_reason":"stop"}\n'
                            b'data:[DONE]\n')
        frames = self.wire("/v1/agent/chat", "Seed-Code")
        self.assertEqual(len(frames), 2)
        self.assertTrue(all("usage" not in frame for frame in frames))
        self.assertEqual(frames[-1]["choices"][0]["finish_reason"], "stop")

    def test_explicit_zero_upstream_counts_are_not_treated_as_missing(self):
        self.http.frames = (
            b'data:{"response":"fixture","finish_reason":"stop","prompt_tokens":0,'
            b'"completion_tokens":0,"total_tokens":0}\n'
            b'data:[DONE]\n'
        )
        usage = self.wire("/v1/chat/completions", "Seed-Code")[-1]
        self.assertEqual(usage["choices"], [])
        self.assertEqual(usage["usage"], {key: 0 for key in fixture.USAGE})

    def test_cache_counts_distinguish_unknown_zero_and_hits(self):
        for cache, expected in (({}, None),
                                ({"cache_read_input_tokens": None}, None),
                                ({"cache_read_input_tokens": "invalid"}, None),
                                ({"cached_tokens": -1}, None),
                                ({"prompt_cache_hit_tokens": 0}, 0),
                                ({"cache_read_input_tokens": "2"}, 2),
                                ({"prompt_tokens_details": {"cached_tokens": 2}}, 2),
                                ({"completion_tokens_details": {"cached_tokens": 5}}, None)):
            with self.subTest(cache=cache):
                self.http.frames = fixture.solo_frames({
                    "response": "fixture", "finish_reason": "stop", **fixture.USAGE, **cache,
                }) + b"data:[DONE]\n"
                usage = self.wire("/v1/agent/chat", "Seed-Code")[-1]["usage"]
                fields, meta = P.usage_fields(P.record_usage.call_args.args[1])
                self.assertFalse(meta["usage_missing"])
                self.assertEqual(meta["cached_reported"], expected is not None)
                self.assertEqual(fields["cached_tokens"], expected or 0)
                self.assertEqual(usage.get("prompt_tokens_details"),
                                 None if expected is None else {"cached_tokens": expected})
                status, body = self.http.post("/v1/chat/completions", "Seed-Code")
                self.assertEqual(status, 200, body)
                self.assertEqual(json.loads(body)["usage"], usage)

    def test_responses_forward_cache_count_in_a_separate_provider_frame(self):
        self.http.frames = fixture.solo_frames(
            {"response": "fixture", "finish_reason": "stop", **fixture.USAGE},
            {"cache_read_input_tokens": 2}) + b"data:[DONE]\n"
        for stream in (False, True):
            with self.subTest(stream=stream):
                status, body = self.http.post("/v1/responses", "GLM-5.3", stream=stream, input="hi")
                self.assertEqual(status, 200, body)
                response = (fixture.response_events(body)[-1]["response"] if stream else json.loads(body))
                self.assertEqual(response["usage"]["input_tokens_details"], {"cached_tokens": 2})
                fields, meta = P.usage_fields(P.record_usage.call_args.args[1])
                self.assertTrue(meta["cached_reported"])
                self.assertEqual(fields["cached_tokens"], 2)

    def test_no_usage_objects_do_not_emit_a_tail(self):
        result = {"content": "fixture", "finish_reason": "stop", "tool_calls": []}
        for missing in (None, {}):
            with self.subTest(missing=missing), patch.object(
                    P, "trae_solo_chat", return_value={**result, "usage": missing}):
                frames = self.wire("/v1/agent/chat", "glm-5.3")
                self.assertEqual(len(frames), 2)
                self.assertTrue(all("usage" not in frame for frame in frames))


if __name__ == "__main__":
    unittest.main()
