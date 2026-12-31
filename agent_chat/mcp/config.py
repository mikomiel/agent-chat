"""Configuration for the optional SessionYard MCP service."""

from __future__ import annotations

import os
import stat

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..config_file import parse_config
from ..models import ChatError
from ..protocol import validate_origin

MAX_CONFIG_BYTES = 65536


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    bind_host: str = Field(default="127.0.0.1", min_length=1, max_length=255)
    port: int = Field(default=8951, ge=1024, le=65535)
    # Internal origin of the SessionYard service. Loopback HTTP is allowed.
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
    # O_NONBLOCK avoids blocking on a FIFO before fstat rejects it; do not require st_uid == geteuid() because
    # service units commonly run unprivileged reading root-owned 0640 config files.
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("not a single-link regular file")
        raw = stream.read(MAX_CONFIG_BYTES + 1)
    if len(raw) > MAX_CONFIG_BYTES:
        raise ValueError(f"CONFIG_INVALID (the file is larger than {MAX_CONFIG_BYTES} bytes)")
    try:
        return parse_config(Config, raw)
    except ValueError as error:  # the text names fields and rules, never a value
        raise ValueError(f"CONFIG_INVALID ({error})") from None
