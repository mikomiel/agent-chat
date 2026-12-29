"""Unit tests for agent_chat.config_file."""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ConfigDict, Field

from agent_chat.config_file import parse_config


class _Nested(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: int = Field(ge=1)


class _Sample(BaseModel):
    model_config = ConfigDict(extra="forbid")
    port: int = Field(ge=1024, le=65535)
    nested: _Nested
    items: list[_Nested] = Field(default_factory=list)


@pytest.mark.parametrize(
    ("raw", "secret_key"),
    [
        (b'{"port": 1, "port": 8082, "nested": {"value": 1}}', "port"),
        (b'{"port": 8082, "p\\u006frt": 8083, "nested": {"value": 1}}', "port"),
        (b'{"port": 8082, "nested": {"value": 1, "value": 2}}', "value"),
        (b'{"port": 8082, "nested": {"value": 1}, "items": [{"value": 1, "value": 2}]}', "value"),
        (b'{"secret_field": 1, "secret_field": 2, "port": 8082, "nested": {"value": 1}}', "secret_field"),
    ],
)
def test_parse_config_rejects_duplicate_json_keys(raw: bytes, secret_key: str) -> None:
    with pytest.raises(ValueError, match="duplicate key") as exc_info:
        parse_config(_Sample, raw)
    assert secret_key not in str(exc_info.value)


def test_parse_config_accepts_unique_keys() -> None:
    raw = b'{"port": 8082, "nested": {"value": 1}, "items": [{"value": 2}, {"value": 3}]}'
    parsed = parse_config(_Sample, raw)
    assert parsed.port == 8082
    assert parsed.nested.value == 1
    assert [item.value for item in parsed.items] == [2, 3]
