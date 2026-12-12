# SPDX-License-Identifier: MIT

"""A token-billed transcription model is priced by the baseline table.

An app that records a speech-to-text call as llm usage (the tokens the endpoint reports) is charged through the
llm rows. Without a row for the model, a transcription settles at $0.00.
"""

from __future__ import annotations

import pytest

from kdcube_ai_app.infra.accounting import usage
from kdcube_ai_app.infra.accounting.pricing import compute_cost_estimate


def test_gpt_4o_mini_transcribe_is_priced():
    entry = usage._find_llm_price("openai", "gpt-4o-mini-transcribe", usage.DEFAULT_PRICE_TABLE)
    assert entry is not None, "gpt-4o-mini-transcribe missing from the baseline price table"
    assert entry["input_tokens_1M"] == 1.25
    assert entry["output_tokens_1M"] == 5.00


def test_a_transcription_usage_line_settles_above_zero(monkeypatch):
    monkeypatch.setattr("kdcube_ai_app.infra.accounting.pricing.price_table", lambda: usage.DEFAULT_PRICE_TABLE)
    line = {"service": "llm", "provider": "openai", "model": "gpt-4o-mini-transcribe",
            "spent": {"input": 1_000_000, "output": 200_000}}
    estimate = compute_cost_estimate([line])
    assert estimate["total_cost_usd"] == pytest.approx(1.25 + 0.2 * 5.00)
    assert estimate["breakdown"][0]["cost_usd"] > 0
