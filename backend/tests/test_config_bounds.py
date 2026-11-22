"""Settings from the environment are held to their bounds."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.core.config import Settings


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("CONNECTION_POOL_SIZE", "0"),
        ("STATE_REFRESH_INTERVAL", "0"),
        ("CONNECTION_QUERY_TIMEOUT", "100000"),
        ("SSE_MAX_STREAMS_PER_USER", "0"),
    ],
)
def test_a_setting_out_of_its_bounds_is_refused(
    monkeypatch: pytest.MonkeyPatch, key: str, value: str
) -> None:
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv(key, value)
    with pytest.raises(ValidationError):
        Settings()


def test_the_defaults_are_within_their_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENVIRONMENT", "development")
    assert Settings().connection_pool_size == 20
