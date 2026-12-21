# -*- coding: utf-8 -*-
"""Shared usage-field parsing for cache-hit accounting.

Prompt cache counts are prompt-side only.  Providers name them differently:

  * OpenAI:    prompt_tokens_details.cached_tokens
  * DeepSeek:  prompt_cache_hit_tokens (+ prompt_cache_miss_tokens)
  * Trae IDE:  cache_read_input_tokens / cache_creation_input_tokens
  * generic:   cached_tokens (top-level or prompt_tokens_details)

A value found under completion_tokens_details is never a cached-prompt count.
Invalid, negative, boolean or non-integral values are treated as "not
reported" rather than silently becoming zero.  An explicit non-negative zero
is a valid reported value (known zero).
"""
from __future__ import annotations

CACHE_HIT_KEYS = ("prompt_cache_hit_tokens", "cache_read_input_tokens",
                  "cached_tokens")


def nonneg_int(value):
    """Return a non-negative int for valid counts, else None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        if not value.is_integer():
            return None
        return int(value) if value >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            number = int(text, 10)
        except ValueError:
            return None
        return number if number >= 0 else None
    return None


def cached_tokens_from(usage):
    """Return (cached_count | None, reported_bool) from prompt-side fields.

    Scans top-level usage and prompt_tokens_details.  When multiple aliases are
    present (some gateways emit a placeholder 0 next to a real nested count),
    the largest valid count wins.  Invalid values are ignored; if no valid value
    exists returns (None, False).
    """
    if not isinstance(usage, dict):
        return None, False
    values = []
    sources = [usage]
    pdet = usage.get("prompt_tokens_details")
    if isinstance(pdet, dict):
        sources.append(pdet)
    for source in sources:
        for key in CACHE_HIT_KEYS:
            if key in source:
                value = nonneg_int(source.get(key))
                if value is not None:
                    values.append(value)
    if not values:
        return None, False
    return max(values), True
