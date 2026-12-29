"""Unit tests for strict JSON configuration parsing."""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from agent_chat.config_file import parse_config


class _SampleConfig(BaseModel):
    bind_host: str
    port: int
    nested: dict[str, int] = {}


def test_parse_config_accepts_unique_keys() -> None:
    cfg = parse_config(_SampleConfig, b'{"bind_host": "127.0.0.1", "port": 8080, "nested": {"a": 1}}')
    assert cfg.port == 8080 and cfg.nested == {"a": 1}


@pytest.mark.parametrize(
    "raw",
    [
        b'{"bind_host": "127.0.0.1", "port": 1, "port": 8082}',
        b'{"bind_host": "127.0.0.1", "port": 8082, "nested": {"secret-key": 1, "secret-key": 2}}',
    ],
)
def test_parse_config_rejects_duplicate_keys_without_echoing_names(raw: bytes) -> None:
    with pytest.raises(ValueError, match="duplicate keys") as caught:
        parse_config(_SampleConfig, raw)
    assert "secret-key" not in str(caught.value)
