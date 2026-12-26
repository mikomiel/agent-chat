"""Configuration for the optional Agent Chat MCP service."""

from __future__ import annotations

from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..config_file import parse_config
from ..models import ChatError
from ..protocol import validate_origin

MAX_CONFIG_BYTES = 65536


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    bind_host: str = Field(default="127.0.0.1", min_length=1, max_length=255)
    port: int = Field(default=8951, ge=1024, le=65535)
    # Internal origin of the Agent Chat service. Loopback HTTP is allowed.
    agent_chat_origin: str
    # Browser-origin allowlist. When unset, no browser origin is accepted.
    public_origin: str | None = None
    # Write tools are not registered unless this is explicitly enabled.
    enable_writes: bool = False
    # Refuse a connection-key call that names no session, also when one session is live. For a key that many processes
    # share: without a name, a session that has not joined would act as the one that has.
    require_session: bool = False

    @field_validator("agent_chat_origin")
    @classmethod
    def valid_service_origin(cls, value: str) -> str:
        try:
            validate_origin(value, allow_service_http=True)
        except ChatError:
            raise ValueError("agent_chat_origin must be a canonical origin") from None
        return value

    @field_validator("public_origin")
    @classmethod
    def valid_public_origin(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                validate_origin(value, https_only=True)
            except ChatError:
                raise ValueError("public_origin must be a canonical HTTPS origin") from None
        return value


def load_config(path: str) -> Config:
    with Path(path).open("rb") as stream:
        raw = stream.read(MAX_CONFIG_BYTES + 1)
    if len(raw) > MAX_CONFIG_BYTES:
        raise ValueError(f"CONFIG_INVALID (the file is larger than {MAX_CONFIG_BYTES} bytes)")
    try:
        return parse_config(Config, raw)
    except ValueError as error:  # the text names fields and rules, never a value
        raise ValueError(f"CONFIG_INVALID ({error})") from None
