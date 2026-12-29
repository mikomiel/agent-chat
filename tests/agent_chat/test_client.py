"""Unit tests for single-pass structured credential redaction in agent_chat.client."""

from __future__ import annotations

import base64
import json
from urllib.parse import quote, quote_plus

import pytest

from agent_chat.client import Client, redact_value

TOKEN, HIDDEN, SPACE_HIDDEN = bytes(range(32)).hex(), "synthetic-hidden/secret+tok=1", "synthetic secret value"
TOKEN_B64 = base64.b64encode(TOKEN.encode()).decode()
TOKEN_B64URL, TOKEN_HEX = base64.urlsafe_b64encode(TOKEN.encode()).decode().rstrip("="), TOKEN.encode().hex()


@pytest.mark.parametrize(
    ("name", "encoded"),
    [
        ("lit", TOKEN), ("up", TOKEN.upper()), ("hid", HIDDEN), ("j_sl", HIDDEN.replace("/", r"\/")),
        ("j_u", "".join(f"\\u{ord(c):04x}" for c in TOKEN)), ("u_q", quote(HIDDEN, safe="")),
        ("u_p", "".join(f"%{b:02x}" for b in TOKEN.encode())), ("u_pl", quote_plus(SPACE_HIDDEN)),
        ("h_d", "".join(f"&#{ord(c)};" for c in TOKEN)), ("h_x", "".join(f"&#x{ord(c):x};" for c in TOKEN)),
        ("h_n", HIDDEN.replace("/", "&sol;").replace("+", "&plus;").replace("=", "&equals;")), ("b64", TOKEN_B64),
        ("b64u", TOKEN_B64URL), ("b64_off", base64.b64encode(f"x{TOKEN}y".encode()).decode()),
        ("b64_suf", f"{TOKEN_B64URL}xyz"), ("hex", TOKEN_HEX), ("hex_d", f"{TOKEN_HEX}f{TOKEN_HEX}"),
        ("ws", " ".join(TOKEN[i : i + 4] for i in range(0, len(TOKEN), 4))),
    ],
)
def test_redact_removes_literal_and_single_layer_reflections(name: str, encoded: str) -> None:
    res = Client("http://127.0.0.1:8443", TOKEN, allow_service_http=True, hidden=(HIDDEN, SPACE_HIDDEN)).redact(
        {"ok": True, "nested": ([{encoded: f"pre {encoded} post"}],)}
    )
    bad = (encoded, TOKEN, TOKEN_B64.rstrip("="), TOKEN_B64URL, TOKEN_HEX, HIDDEN, SPACE_HIDDEN)
    assert all(s not in json.dumps(res) for s in bad), name
    k, v = next(iter(res["nested"][0][0].items()))
    assert res["ok"] is True and "[REDACTED]" in k and "[REDACTED]" in v


def test_redact_preserves_benign_text_and_disambiguates_colliding_keys() -> None:
    other = "deadbeef" * 8
    clean = {"u": "https://x.invalid/a%20b?x=1&amp;y=2", "n": r"a\nb", "h": "&lt;t&gt;", "d": other, "t": (1, [])}
    assert redact_value(clean, (TOKEN, HIDDEN)) == clean and redact_value(clean, ("",)) == clean
    col = redact_value({TOKEN_HEX: 1, TOKEN_B64: 2, "[REDACTED]": 3}, (TOKEN,))
    assert len(col) == 3 and sorted(col.values()) == [1, 2, 3] and col["[REDACTED]"] == 3
