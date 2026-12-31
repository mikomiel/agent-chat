"""Wire-format helpers shared by the server and the CLI client.

This module must never import `psycopg`: the `sessionyard` CLI runs without the
optional `server` extra; a test pins that client-only import boundary.
"""

import re
from hashlib import sha256
from urllib.parse import urlsplit

from .contract import ChatError


def token_digest(token: str) -> str:
    # v1 credentials are 32 random bytes encoded as lowercase hexadecimal.
    if re.fullmatch(r"[0-9a-f]{64}", token) is None:
        raise ChatError("UNAUTHENTICATED")
    return sha256(token.encode("ascii")).hexdigest()


# The join carries the digest of a connection key in a header, not in the body: an older server refuses an unknown
# body field and ignores an unknown header.
CONNECTION_KEY_DIGEST_HEADER = "Agent-Chat-Connection-Key-Digest"
# A header for the same reason: an older server refuses an unknown body field. It asks for the room and session names.
JOIN_NAMES_HEADER = "Agent-Chat-Join-Names"
# The percent-encoded native session ID that names one of the live instances under the presented connection key.
NATIVE_SESSION_HEADER = "Agent-Chat-Native-Session"


def connection_key_digest(token: str) -> str | None:
    """The digest of a connection key, or None for any other bearer.

    A key is `ack_` and at least 32 random bytes in unpadded base64url. The prefix is not hexadecimal, so
    `token_digest` refuses every key, and a key is never looked up as another credential.
    """
    if re.fullmatch(r"ack_[A-Za-z0-9_-]{43,128}", token) is None:
        return None
    return sha256(token.encode("ascii")).hexdigest()


# The largest cursor `cursor()` accepts. As a `before` cursor it lies above the event clock, which `history`
# reads as "the newest page"; clients use it to start a backward read without knowing the clock.
MAX_CURSOR = 9223372036854775807


def cursor(value: str) -> int:
    if re.fullmatch(r"[0-9]{1,19}", value) is None or int(value) > MAX_CURSOR:
        raise ChatError("INVALID_CURSOR")
    return int(value)


def session_label(harness: str, host: str, native_session_id: str) -> str:
    """The stored label of a session, which is also a selector alias."""
    return f"{harness}@{host}/{native_session_id}"


def _internal_service_host(host: str) -> bool:
    """A single-label DNS service name, never an IP literal or numeric shorthand."""
    return (
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", host) is not None
        and any(char.isalpha() for char in host)
        and not host.startswith(("0x", "0X"))
    )


def validate_origin(origin: str, *, https_only: bool = False, allow_service_http: bool = False) -> None:
    """Accept a canonical origin; loopback HTTP is allowed unless `https_only`.

    Browsers omit a default port from `Origin`, so an explicit `:443` or `:80` is not canonical.
    `allow_service_http` additionally accepts HTTP for a single-label DNS name, for an
    internal container service. It never permits a dotted HTTP hostname.
    """
    try:
        parsed = urlsplit(origin)
        if (
            not origin.isascii()
            or any(ord(char) <= 32 or ord(char) == 127 for char in origin)
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or origin != parsed.scheme + "://" + parsed.netloc.lower()
            or parsed.scheme not in (("https",) if https_only else ("https", "http"))
            or (
                parsed.scheme == "http"
                and parsed.hostname not in ("127.0.0.1", "::1")
                and not (allow_service_http and _internal_service_host(parsed.hostname))
            )
            or parsed.port == 0
            or (parsed.scheme, parsed.port) in (("https", 443), ("http", 80))
        ):
            raise ValueError("invalid origin")
    except ValueError:
        raise ChatError("INVALID_ORIGIN") from None
