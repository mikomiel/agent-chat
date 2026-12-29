"""Unit tests for structured credential redaction in agent_chat.client."""

from __future__ import annotations

import base64
import functools
import json
import time
from urllib.parse import quote, quote_plus

import pytest

from agent_chat.client import Client, redact_value


def _b64(v: str) -> str:
    return base64.b64encode(v.encode("ascii")).decode("ascii")


def _split(v: str, n: int = 4, sep: str = " ") -> str:
    return sep.join(v[i : i + n] for i in range(0, len(v), n))


def _repeat(fn, v: str, layers: int) -> str:
    return functools.reduce(lambda acc, _: fn(acc), range(layers), v)


TOKEN, HIDDEN, SPACE_HIDDEN = bytes(range(32)).hex(), "synthetic-hidden/secret+tok=1", "synthetic secret value"
TOKEN_B64, TOKEN_HEX = _b64(TOKEN), TOKEN.encode("ascii").hex()
TOKEN_B64_U, TOKEN_B64URL = TOKEN_B64.rstrip("="), base64.urlsafe_b64encode(TOKEN.encode("ascii")).decode().rstrip("=")
HEX_2, B64_2 = TOKEN_HEX.encode("ascii").hex(), _b64(TOKEN_B64)
SPLIT_H, SPLIT_B64 = _split(TOKEN_HEX), _split(TOKEN_B64, 8)
URL_5 = _repeat(lambda v: quote(v, safe=""), HIDDEN, 5)


@pytest.mark.parametrize(
    ("name", "encoded"),
    [
        ("lit", TOKEN), ("up", TOKEN.upper()), ("hid", HIDDEN), ("j_sl", HIDDEN.replace("/", r"\/")),
        ("j_u", "".join(f"\\u{ord(c):04x}" for c in TOKEN)), ("u_q", quote(HIDDEN, safe="")),
        ("u_p", "".join(f"%{b:02x}" for b in TOKEN.encode())), ("u_pl", quote_plus(SPACE_HIDDEN)),
        ("u_2", _repeat(lambda v: quote(v, safe=""), HIDDEN, 2)), ("u_5", URL_5),
        ("u_pt", f"%{ord(TOKEN[0]):02x}{TOKEN[1:]}"), ("b64", TOKEN_B64), ("b64_up", _b64(TOKEN.upper())),
        ("b64u", TOKEN_B64URL), ("b64_w", f"pre:{TOKEN_B64}"), ("b64_url", f"https://x.invalid/?t={TOKEN_B64}"),
        ("b64_id", f"id_{TOKEN_B64URL}"), ("b64_off", _b64(f"x{TOKEN}y")), ("b64_suf", f"{TOKEN_B64URL}xyz"),
        ("b64_dab", f"{TOKEN_B64_U}ab{TOKEN_B64_U}"), ("b64_da", f"{TOKEN_B64_U}a{TOKEN_B64_U}"),
        ("b64_ws", SPLIT_B64), ("u_b64", quote(TOKEN_B64, safe="")), ("hex", TOKEN_HEX),
        ("hex_up", TOKEN.upper().encode().hex().upper()), ("hex_o", f"f{TOKEN_HEX}"), ("hex_eo", f"f{TOKEN_HEX}0"),
        ("hex_ws", SPLIT_H), ("hex_2", HEX_2), ("b64_2", B64_2), ("b64_qh", _b64(quote(TOKEN_HEX, safe=""))),
        ("b64_ph", _b64("".join(f"%{b:02x}" for b in TOKEN_HEX.encode()))), ("hex_b64", TOKEN_B64.encode().hex()),
        ("b64_qp", _b64(quote_plus(SPACE_HIDDEN))), ("sp_h2", _split(_split(TOKEN_HEX).encode().hex())),
        ("sp_b2", _split(_b64(SPLIT_B64))), ("h_d", "".join(f"&#{ord(c)};" for c in TOKEN)),
        ("h_x", "".join(f"&#x{ord(c):x};" for c in TOKEN)), ("sp_1", _split(TOKEN)),
        ("h_n", HIDDEN.replace("/", "&sol;").replace("+", "&plus;").replace("=", "&equals;")),
        ("sp_w", _split(TOKEN, 8, "\n\t ")),
    ],
)
def test_redact_removes_literal_and_encoded_reflections(name: str, encoded: str) -> None:
    res = Client("http://127.0.0.1:8443", TOKEN, allow_service_http=True, hidden=(HIDDEN, SPACE_HIDDEN, "")).redact(
        {"ok": True, "nested": [{encoded: f"pre {encoded} post"}]}
    )
    bad = (encoded, TOKEN, TOKEN_B64_U, TOKEN_B64URL, TOKEN_HEX, HIDDEN, SPACE_HIDDEN)
    assert all(s not in json.dumps(res) for s in bad), name
    k, v = next(iter(res["nested"][0].items()))
    assert res["ok"] is True and "[REDACTED]" in k and "[REDACTED]" in v


def test_redact_repeats_prose_adjacent_collisions_and_bounds() -> None:
    other, special = "deadbeef" * 8, 'tok"\\/\n😀'
    clean = {"u": "https://example.invalid/a%20b?x=1&amp;y=2", "n": r"a\nb", "h": "&lt;t&gt;", "b": _b64(_b64(other)),
             "x": other.encode().hex(), "t": (1, 2.5, True, None, [])}
    assert redact_value(clean, (TOKEN, HIDDEN, "")) == clean and redact_value(clean, ("",)) == clean
    assert redact_value({"a": json.dumps({"k": special}), "b": json.dumps(special)[1:-1]}, (special,)) == {
        "a": '{"k": "[REDACTED]"}', "b": "[REDACTED]",
    }
    cases = [
        (f"{TOKEN_HEX}f{TOKEN_HEX}", "[REDACTED]f[REDACTED]"), (f"{HEX_2}:{HEX_2}", "[REDACTED]:[REDACTED]"),
        (f"{B64_2} | {B64_2}", "[REDACTED] | [REDACTED]"), (f"note: {SPLIT_H} end", "note: [REDACTED] end"),
        (f"value {SPLIT_B64}", "value [REDACTED]"), (f"a &amp; b {quote(HIDDEN, safe='')}", "a &amp; b [REDACTED]"),
        (f"{HEX_2}:{HEX_2}".encode().hex(), "[REDACTED]3a[REDACTED]"),
        (_b64(f"{B64_2} | {B64_2}"), "[REDACTED]IHwg[REDACTED]"),
    ]
    assert all(redact_value({"e": s}, (TOKEN, HIDDEN)) == {"e": exp} for s, exp in cases)
    plus_cases = ("ab&plus;cd", r"ab\u002Bcd", "ab&plus;cd".encode().hex(), r"ab\u002Bcd".encode().hex(),
                  _b64("ab&plus;cd"), _b64("ab&plus;cd").encode().hex())
    assert all(redact_value({"e": s}, ("ab cd",)) == {"e": "[REDACTED]"} for s in plus_cases)
    col = redact_value({TOKEN_HEX: 1, TOKEN_B64: 2, "[REDACTED]": 3}, (TOKEN,))
    assert len(col) == 3 and sorted(col.values()) == [1, 2, 3] and col["[REDACTED]"] == 3
    for val in (URL_5, _repeat(lambda v: quote(v, safe=""), HIDDEN, 25)):
        assert redact_value({"e": f"pre {val} post"}, (HIDDEN,)) == {"e": "pre [REDACTED] post"}
    assert redact_value({"e": f"pre {_repeat(_b64, TOKEN, 18)} post"}, (TOKEN,)) == {"e": "pre [REDACTED] post"}
    benign = " ".join("deadbeef" * 8 for _ in range(3500))
    for bomb, check in (("%" + "25" * 131_072 + "41", "[REDACTED]"), ("33" * 131_072, None), (benign, benign)):
        t0 = time.monotonic()
        got = redact_value({"e": bomb}, (TOKEN,))["e"]
        assert time.monotonic() - t0 < 5.0 and (check is None or got == check)
