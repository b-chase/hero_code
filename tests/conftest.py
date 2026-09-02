"""Shared test fixtures for the hero_code suite.

Tests run inside an HC agent session inherit the session's ``HC_*`` env vars,
which makes two tests that assert on the *absence* of an ambient credential
fail unless they scrub. This autouse fixture strips every ``HC_*`` var before
each test so the ambient session cannot leak into test assertions; tests that
need a specific value still set it via ``monkeypatch.setenv``.
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def _scrub_ambient_hc_env() -> None:
    for key in list(os.environ):
        if key.startswith("HC_"):
            os.environ.pop(key, None)
