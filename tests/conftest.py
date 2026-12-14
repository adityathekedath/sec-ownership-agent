"""Shared test setup: unit tests never touch the network or the real Claude API."""

import pytest

from secagent import pipeline


@pytest.fixture(autouse=True)
def no_real_llm(monkeypatch):
    monkeypatch.setattr(pipeline, "make_llm", lambda: None)
