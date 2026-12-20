"""Shared test setup."""

import pytest


@pytest.fixture(autouse=True)
def _private_lock_dir(tmp_path, monkeypatch):
    """Link locks (comrade/linklock.py) go in a directory of the test's own, so a
    test never finds a real bridge's lock on the same endpoint and starts parked."""
    monkeypatch.setenv("COMRADE_LOCK_DIR", str(tmp_path))
