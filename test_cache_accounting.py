# -*- coding: utf-8 -*-
"""Cache-hit accounting and prompt-cache stability regressions."""
import datetime
import io
import json
import unittest
from unittest import mock

import trae_agent_v3 as V
import trae_anthropic as A
import trae_proxy as P
import trae_usage as U


class CacheCountParsing(unittest.TestCase):
    def test_prompt_side_aliases_and_precedence(self):
        cases = [
            ({"prompt_cache_hit_tokens": 7}, (7, True)),
            ({"cache_read_input_tokens": "5"}, (5, True)),
            ({"cached_tokens": 4}, (4, True)),
            ({"prompt_tokens_details": {"cached_tokens": 3}}, (3, True)),
            ({"prompt_tokens_details": {"cache_read_input_tokens": 6}}, (6, True)),
            # A placeholder 0 next to a real nested count must not hide the hit.
            ({"cache_read_input_tokens": 0,
              "prompt_tokens_details": {"cached_tokens": 8}}, (8, True)),
            ({"prompt_cache_hit_tokens": 0}, (0, True)),
            ({"cached_tokens": "0"}, (0, True)),
        ]
        for usage, expected in cases:
            with self.subTest(usage=usage):
                self.assertEqual(U.cached_tokens_from(usage), expected)

    def test_invalid_or_completion_side_counts_are_unknown(self):
        for usage in (
            {}, None, {"cached_tokens": None}, {"cached_tokens": -1},
            {"cache_read_input_tokens": "invalid"}, {"cached_tokens": True},
            {"cached_tokens": 1.5}, {"completion_tokens_details": {"cached_tokens": 5}},
            {"completion_tokens_details": {"cache_read_input_tokens": 9}},
            {"prompt_tokens_details": {"cached_tokens": -3}},
        ):
            with self.subTest(usage=usage):
                self.assertEqual(U.cached_tokens_from(usage), (None, False))

    def test_usage_fields_unknown_zero_and_completion_details(self):
        fields, meta = P.usage_fields({"prompt_tokens": 100, "completion_tokens": 10,
                                       "total_tokens": 110})
        self.assertFalse(meta["cached_reported"])
        self.assertEqual(fields["cached_tokens"], 0)
        fields, meta = P.usage_fields({"prompt_tokens": 100, "completion_tokens": 10,
                                       "total_tokens": 110,
                                       "completion_tokens_details": {"cached_tokens": 90}})
        self.assertFalse(meta["cached_reported"])
        fields, meta = P.usage_fields({"prompt_tokens": 100, "completion_tokens": 10,
                                       "total_tokens": 110, "prompt_cache_hit_tokens": 0})
        self.assertTrue(meta["cached_reported"])
        self.assertEqual(fields["cached_tokens"], 0)
        fields, meta = P.usage_fields({"prompt_tokens": 100, "completion_tokens": 10,
                                       "total_tokens": 110, "cache_read_input_tokens": -1})
        self.assertFalse(meta["cached_reported"])
        self.assertEqual(fields["cached_tokens"], 0)
        fields, meta = P.usage_fields({"prompt_tokens": 100, "completion_tokens": 10,
                                       "total_tokens": 110,
                                       "cache_read_input_tokens": 0,
                                       "prompt_tokens_details": {"cached_tokens": 40}})
        self.assertTrue(meta["cached_reported"])
        self.assertEqual(fields["cached_tokens"], 40)

    def test_trae_usage_to_openai_preserves_cache_without_fabricating_zero(self):
        converted = P.trae_usage_to_openai({
            "prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
            "cache_read_input_tokens": 0,
            "prompt_tokens_details": {"cached_tokens": 40, "audio_tokens": 2},
            "completion_tokens_details": {"reasoning_tokens": 7, "accepted": 3},
        })
        self.assertEqual(converted["prompt_tokens_details"]["cached_tokens"], 40)
        self.assertEqual(converted["prompt_tokens_details"]["audio_tokens"], 2)
        self.assertEqual(converted["completion_tokens_details"]["reasoning_tokens"], 7)
        self.assertEqual(converted["completion_tokens_details"]["accepted"], 3)
        self.assertEqual(converted["cache_read_input_tokens"], 40)
        unknown = P.trae_usage_to_openai({
            "prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
            "completion_tokens_details": {"cached_tokens": 90}})
        self.assertNotIn("cached_tokens", unknown.get("prompt_tokens_details") or {})
        self.assertNotIn("cache_read_input_tokens", unknown)
        fields, meta = P.usage_fields(unknown)
        self.assertFalse(meta["cached_reported"])
        self.assertEqual(fields["cached_tokens"], 0)
        deepseek = P.trae_usage_to_openai({"prompt_tokens": 80, "completion_tokens": 5,
                                           "prompt_cache_hit_tokens": 33})
        self.assertEqual(deepseek["prompt_tokens_details"]["cached_tokens"], 33)
        self.assertEqual(P.usage_fields(deepseek)[0]["cached_tokens"], 33)

    def test_responses_and_anthropic_usage_read_prompt_side_aliases(self):
        for usage, expected in (
            ({"prompt_tokens": 100, "completion_tokens": 20, "cache_read_input_tokens": 30}, 30),
            ({"prompt_tokens": 100, "completion_tokens": 20, "prompt_cache_hit_tokens": 25}, 25),
            ({"prompt_tokens": 100, "completion_tokens": 20,
              "prompt_tokens_details": {"cached_tokens": 40}}, 40),
        ):
            with self.subTest(usage=usage):
                resp = P._responses_usage(usage)
                self.assertEqual(resp["input_tokens_details"]["cached_tokens"], expected)
                anth = A.chat_usage_to_anthropic(usage)
                self.assertEqual(anth["cache_read_input_tokens"], expected)
                self.assertEqual(anth["input_tokens"] + anth["cache_read_input_tokens"], 100)
        wrong = {"prompt_tokens": 100, "completion_tokens": 20,
                 "completion_tokens_details": {"cached_tokens": 60}}
        self.assertEqual(P._responses_usage(wrong)["input_tokens_details"]["cached_tokens"], 0)
        self.assertEqual(A.chat_usage_to_anthropic(wrong)["cache_read_input_tokens"], 0)
        self.assertEqual(A.chat_usage_to_anthropic(wrong)["input_tokens"], 100)


class AgentV3UsageAndStability(unittest.TestCase):
    ACCOUNT = {"uid": "acct-cache", "token": "tok", "device_id": "123456789012345",
               "machine_id": "b" * 64, "realm": "cn", "extra": {}}
    MODEL = "deepseek-v4.1-flash-1214"

    def test_token_usage_frames_merge_and_keep_cache_aliases(self):
        events = [
            ("token_usage", {"prompt_tokens": 100, "completion_tokens": 0, "total_tokens": 100}),
            ("token_usage", {"cache_read_input_tokens": 0,
                             "prompt_tokens_details": {"cached_tokens": 64}}),
            ("token_usage", {"completion_tokens": 12, "reasoning_tokens": 5,
                             "credits": 3, "billable": True}),
            ("thought", {"thought": "ok"}),
            ("turn_completion", {"task_completion": True}),
        ]
        raw = b"".join(("event: %s\ndata: %s\n\n" % (n, json.dumps(o))).encode()
                       for n, o in events)
        deltas = list(V.iter_deltas(io.BytesIO(raw)))
        usage = next(u for _d, _r, u in deltas if u)
        self.assertEqual(usage["prompt_tokens"], 100)
        self.assertEqual(usage["completion_tokens"], 12)
        self.assertEqual(usage["reasoning_tokens"], 5)
        self.assertEqual(usage["credits"], 3)
        self.assertTrue(usage["billable"])
        fields = P.trae_usage_to_openai(usage)
        self.assertEqual(fields["prompt_tokens_details"]["cached_tokens"], 64)
        self.assertEqual(fields["completion_tokens_details"]["reasoning_tokens"], 5)
        self.assertEqual(P.usage_fields(fields)[0]["cached_tokens"], 64)

    def test_token_usage_deepseek_alias_and_nested_only(self):
        for event, expected in (
            ({"prompt_tokens": 50, "completion_tokens": 1, "prompt_cache_hit_tokens": 20}, 20),
            ({"prompt_tokens": 50, "completion_tokens": 1, "cached_tokens": 15}, 15),
            ({"prompt_tokens": 50, "completion_tokens": 1,
              "prompt_tokens_details": {"cached_tokens": 30}}, 30),
            ({"prompt_tokens": 50, "completion_tokens": 1,
              "completion_tokens_details": {"cached_tokens": 30}}, None),
        ):
            with self.subTest(event=event):
                raw = b"".join(("event: %s\ndata: %s\n\n" % (n, json.dumps(o))).encode()
                               for n, o in (("token_usage", event),
                                            ("thought", {"thought": "ok"}),
                                            ("turn_completion", {"task_completion": True})))
                usage = next(u for _d, _r, u in V.iter_deltas(io.BytesIO(raw)) if u)
                converted = P.trae_usage_to_openai(usage)
                fields, meta = P.usage_fields(converted)
                self.assertEqual(fields["cached_tokens"], expected or 0)
                self.assertEqual(meta["cached_reported"], expected is not None)
                if expected is not None:
                    self.assertEqual(converted["prompt_tokens_details"]["cached_tokens"], expected)

    def test_conversation_id_stable_session_fresh_and_prefix_stable(self):
        first = {"messages": [{"role": "user", "content": "hello"}]}
        second = {"messages": [{"role": "user", "content": "hello"},
                               {"role": "assistant", "content": "hi"},
                               {"role": "user", "content": "next question"}]}
        other = {"messages": [{"role": "user", "content": "another conversation"}]}
        body1 = V.build_task_body(self.ACCOUNT, first, self.MODEL, uploader=lambda *a: "x",
                                  session_scope="key-a",
                                  now=datetime.datetime(2026, 12, 22, 0, 1, 2))
        body2 = V.build_task_body(self.ACCOUNT, second, self.MODEL, uploader=lambda *a: "x",
                                  session_scope="key-a",
                                  now=datetime.datetime(2026, 12, 22, 23, 58, 59))
        body3 = V.build_task_body(self.ACCOUNT, other, self.MODEL, uploader=lambda *a: "x",
                                  session_scope="key-a")
        body4 = V.build_task_body(self.ACCOUNT, first, self.MODEL, uploader=lambda *a: "x",
                                  session_scope="key-b")
        self.assertEqual(body1["conversation_id"], body2["conversation_id"])
        self.assertNotEqual(body1["conversation_id"], body3["conversation_id"])
        self.assertNotEqual(body1["conversation_id"], body4["conversation_id"])
        self.assertNotEqual(body1["session_id"], body2["session_id"])
        vars1 = json.loads(body1["render_context"]["variables"])
        vars2 = json.loads(body2["render_context"]["variables"])
        # Prefix-affecting dynamic fields stay byte-identical within one day.
        self.assertEqual(vars1["current_time"], vars2["current_time"])
        self.assertEqual(vars1["date"], vars2["date"])
        self.assertTrue(vars2["input"].startswith(vars1["input"]))
        next_day = V.build_task_body(self.ACCOUNT, first, self.MODEL, uploader=lambda *a: "x",
                                     session_scope="key-a",
                                     now=datetime.datetime(2026, 12, 23, 0, 0, 1))
        self.assertNotEqual(json.loads(next_day["render_context"]["variables"])["date"],
                            vars1["date"])


class SoloSessionIdentity(unittest.TestCase):
    def test_solo_body_session_id_stable_and_request_id_unique(self):
        first = {"messages": [{"role": "user", "content": "hello"}]}
        second = {"messages": [{"role": "user", "content": "hello"},
                               {"role": "assistant", "content": "hi"},
                               {"role": "user", "content": "next"}]}
        tool_turn = {"messages": [
            {"role": "user", "content": "hello"},
            {"role": "assistant", "content": None, "tool_calls": [
                {"id": "c1", "type": "function",
                 "function": {"name": "f", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "c1", "content": "ok"}]}
        b1 = P._solo_body(first, "glm-5.3", session_scope="key-a")
        b2 = P._solo_body(second, "glm-5.3", session_scope="key-a")
        b3 = P._solo_body(tool_turn, "glm-5.3", session_scope="key-a")
        b4 = P._solo_body({"messages": [{"role": "user", "content": "other"}]},
                          "glm-5.3", session_scope="key-a")
        b5 = P._solo_body(first, "glm-5.3", session_scope="key-b")
        self.assertEqual(b1["session_id"], b2["session_id"])
        self.assertEqual(b1["session_id"], b3["session_id"])
        self.assertNotEqual(b1["session_id"], b4["session_id"])
        self.assertNotEqual(b1["session_id"], b5["session_id"])
        self.assertNotEqual(b1["request_id"], b2["request_id"])
        self.assertEqual(len(b1["session_id"]), 36)
        self.assertEqual(len(b1["request_id"]), 36)
        # Explicit conversation/session id wins over first-message fallback.
        b6 = P._solo_body(dict(first, metadata={"conversation_id": "conv-xyz"}),
                          "glm-5.3", session_scope="key-a")
        b7 = P._solo_body(dict(first, conversation_id="conv-xyz"),
                          "glm-5.3", session_scope="key-a")
        self.assertEqual(b6["session_id"], b7["session_id"])
        self.assertNotEqual(b6["session_id"], b1["session_id"])

    def test_solo_stream_response_keeps_cache_counts_without_fabrication(self):
        def stream(usage_fields):
            event = {"response": "ok", "finish_reason": "stop",
                     "prompt_tokens": 100, "completion_tokens": 10,
                     "total_tokens": 110}
            event.update(usage_fields)
            return io.BytesIO(("data:%s\ndata:[DONE]\n" % json.dumps(event)).encode())
        deltas = list(P._solo_deltas(stream({"cache_read_input_tokens": 0,
                                             "prompt_tokens_details": {"cached_tokens": 64}})))
        usage = next(u for _d, _r, u in deltas if u)
        self.assertEqual(usage["prompt_tokens_details"]["cached_tokens"], 64)
        fields, meta = P.usage_fields(usage)
        self.assertTrue(meta["cached_reported"])
        self.assertEqual(fields["cached_tokens"], 64)
        deltas = list(P._solo_deltas(stream({})))
        usage = next(u for _d, _r, u in deltas if u)
        self.assertNotIn("prompt_tokens_details", usage)
        fields, meta = P.usage_fields(usage)
        self.assertFalse(meta["cached_reported"])
        self.assertEqual(fields["cached_tokens"], 0)


if __name__ == "__main__":
    unittest.main()
