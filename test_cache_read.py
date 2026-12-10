import unittest
import trae_anthropic as anthropic
import trae_proxy as proxy


class CacheReadTest(unittest.TestCase):
    def test_conversion_and_accounting(self):
        for raw, expected in [({}, None), ({'cache_read_input_tokens': 4}, 4),
                ({'prompt_tokens_details': {'cached_tokens': 7}}, 7),
                ({'input_tokens_details': {'cached_tokens': '8'}}, 8),
                ({'completion_tokens_details': {'cached_tokens': 5}}, 5),
                ({'prompt_cache_hit_tokens': 0, 'prompt_tokens_details': {'cached_tokens': 3}}, 0)]:
            with self.subTest(raw=raw):
                chat = proxy.trae_usage_to_openai(dict(raw, prompt_tokens=10))
                fields, meta = proxy.usage_fields(chat)
                self.assertEqual(meta['cached_reported'], expected is not None)
                self.assertEqual(fields['cached_tokens'], expected or 0)
                self.assertEqual(proxy._responses_usage(chat)['input_tokens_details']['cached_tokens'], expected or 0)
                self.assertEqual(anthropic.chat_usage_to_anthropic(chat)['input_tokens'], 10 - (expected or 0))
