"""Helpers for normalizing provider response text."""

from __future__ import annotations

import re

_THINK_WRAPPER = re.compile(r"^<(think|reasoning)>.*?</\1>", re.IGNORECASE | re.DOTALL)


def strip_leading_think_wrapper(value: str) -> str:
    """Remove complete leading think or Bedrock Runtime reasoning blocks.

    The match is deliberately anchored at the start of the response.  This
    keeps literal ``<think>`` markup inside a JSON string or ordinary answer
    untouched and leaves malformed/unclosed wrappers for strict validation to
    reject instead of guessing where the final answer begins.
    """

    text = str(value or "").strip()
    while match := _THINK_WRAPPER.match(text):
        text = text[match.end():].lstrip()
    return text
