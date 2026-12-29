"""Unit tests for structured credential redaction in agent_chat.client."""

from __future__ import annotations

import base64
import json
import time
from urllib.parse import quote, quote_plus

import pytest

from agent_chat.client import Client, redact_value


def _repeat_quote(value: str, layers: int) -> str:
    for _ in range(layers):
        value = quote(value, safe="")
    return value


TOKEN = bytes(range(32)).hex()
HIDDEN = "synthetic-hidden/secret+tok=1"
SPACE_HIDDEN = "synthetic secret value"
TOKEN_B64 = base64.b64encode(TOKEN.encode("ascii")).decode("ascii")
TOKEN_B64_UNPADDED = TOKEN_B64.rstrip("=")
TOKEN_B64URL = base64.urlsafe_b64encode(TOKEN.encode("ascii")).decode("ascii").rstrip("=")
TOKEN_HEX = TOKEN.encode("ascii").hex()
URL_5LAYER = _repeat_quote(HIDDEN, 5)


@pytest.mark.parametrize(
    ("name", "encoded"),
    [
        ("literal", TOKEN), ("upper", TOKEN.upper()), ("hidden_literal", HIDDEN),
        ("json_unicode", "".join(f"\\u{ord(ch):04x}" for ch in TOKEN)),
        ("json_slash", HIDDEN.replace("/", r"\/")),
        ("url_percent", "".join(f"%{byte:02x}" for byte in TOKEN.encode("ascii"))),
        ("url_quote_hidden", quote(HIDDEN, safe="")), ("url_quote_plus", quote_plus(SPACE_HIDDEN)),
        ("url_double", _repeat_quote(HIDDEN, 2)), ("url_5layer", URL_5LAYER),
        ("url_partial", f"%{ord(TOKEN[0]):02x}{TOKEN[1:]}"),
        ("b64", TOKEN_B64), ("b64_upper", base64.b64encode(TOKEN.upper().encode("ascii")).decode("ascii")),
        ("b64url", TOKEN_B64URL), ("b64_wrapped", f"prefix:{TOKEN_B64}"),
        ("b64_query", f"https://example.invalid/?token={TOKEN_B64}"),
        ("b64_prefixed_url", f"id_{TOKEN_B64URL}"),
        ("b64_offset", base64.b64encode(f"x{TOKEN}y".encode("ascii")).decode("ascii")),
        ("b64url_suffix", f"{TOKEN_B64URL}xyz"),
        ("b64_dual_ab", f"{TOKEN_B64_UNPADDED}ab{TOKEN_B64_UNPADDED}"),
        ("b64_dual_a", f"{TOKEN_B64_UNPADDED}a{TOKEN_B64_UNPADDED}"),
        ("b64_ws", " ".join(TOKEN_B64[i : i + 8] for i in range(0, len(TOKEN_B64), 8))),
        ("url_b64", quote(TOKEN_B64, safe="")),
        ("hex", TOKEN_HEX), ("hex_upper", TOKEN.upper().encode("ascii").hex().upper()),
        ("hex_odd", f"f{TOKEN_HEX}"), ("hex_even_odd_offset", f"f{TOKEN_HEX}0"),
        ("hex_dual_offset", f"{TOKEN_HEX}f{TOKEN_HEX}"),
        ("hex_ws", " ".join(TOKEN_HEX[i : i + 4] for i in range(0, len(TOKEN_HEX), 4))),
        ("html_dec", "".join(f"&#{ord(ch)};" for ch in TOKEN)),
        ("html_hex", "".join(f"&#x{ord(ch):x};" for ch in TOKEN)),
        ("html_named", HIDDEN.replace("/", "&sol;").replace("+", "&plus;").replace("=", "&equals;")),
        ("split_spaces", " ".join(TOKEN[i : i + 4] for i in range(0, len(TOKEN), 4))),
        ("split_ws", "\n\t ".join(TOKEN[i : i + 8] for i in range(0, len(TOKEN), 8))),
    ],
)
def test_redact_removes_literal_and_encoded_reflections(name: str, encoded: str) -> None:
    client = Client("http://127.0.0.1:8443", TOKEN, allow_service_http=True, hidden=(HIDDEN, SPACE_HIDDEN, ""))
    result = client.redact({"ok": True, "count": 2, "nested": [{encoded: f"pre {encoded} post"}]})
    dumped = json.dumps(result)
    forbidden = (encoded, TOKEN, TOKEN_B64_UNPADDED, TOKEN_B64URL, TOKEN_HEX, HIDDEN, SPACE_HIDDEN)
    assert all(s not in dumped for s in forbidden), name
    assert result["ok"] is True and result["count"] == 2
    key, value = next(iter(result["nested"][0].items()))
    assert "[REDACTED]" in key and "[REDACTED]" in value


def test_redact_preserves_non_credential_json_and_handles_special_json_escapes() -> None:
    other = "deadbeef" * 8
    payload = {
        "url": "https://example.invalid/a%20b?x=1&amp;y=2", "note": r"line1\nline2",
        "html": "Use &lt;tag&gt; and &#39;quotes&#39;",
        "b64": base64.b64encode(other.encode("ascii")).decode("ascii"),
        "digest": other, "values": (1, 2.5, True, False, None, []),
    }
    assert redact_value(payload, (TOKEN, HIDDEN, "")) == payload and redact_value(payload, ("",)) == payload
    special = 'tok"\\/\n😀'
    assert redact_value({"a": json.dumps({"k": special}), "b": json.dumps(special)[1:-1]}, (special,)) == {
        "a": '{"k": "[REDACTED]"}', "b": "[REDACTED]",
    }
    assert redact_value({"echo": f"a &amp; b {quote(HIDDEN, safe='')}"}, (HIDDEN,)) == {"echo": "a &amp; b [REDACTED]"}
    assert redact_value({"echo": f"{TOKEN_HEX}f{TOKEN_HEX}"}, (TOKEN,)) == {"echo": "[REDACTED]f[REDACTED]"}


def test_redact_disambiguates_colliding_keys_and_bounds_deep_encoding() -> None:
    collided = redact_value({TOKEN_HEX: 1, TOKEN_B64: 2, "[REDACTED]": 3}, (TOKEN,))
    assert len(collided) == 3 and sorted(collided.values()) == [1, 2, 3] and collided["[REDACTED]"] == 3
    assert TOKEN_HEX not in json.dumps(collided) and TOKEN_B64 not in json.dumps(collided)
    assert redact_value({"echo": f"pre {_repeat_quote(HIDDEN, 25)} post"}, (HIDDEN,)) == {
        "echo": "pre [REDACTED] post"
    }
    assert redact_value({"echo": f"pre {URL_5LAYER} post"}, (HIDDEN,)) == {"echo": "pre [REDACTED] post"}
    bomb = "%" + "25" * 131_072 + "41"
    start = time.monotonic()
    assert redact_value({"echo": bomb}, (TOKEN,)) == {"echo": "[REDACTED]"}
    assert time.monotonic() - start < 1.0
