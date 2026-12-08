"""Checks for the filtered client/agent OpenAPI contract."""

import json
import re
from pathlib import Path

from agent_chat.openapi import build_openapi
from agent_chat.protocol import EXPIRES_HEADER, MAX_EPOCH_MS, SERVER_TIME_HEADER, epoch_ms


def test_openapi_is_filtered_to_client_and_agent_paths():
    spec = build_openapi()
    paths = set(spec["paths"])
    assert paths
    assert all(path.startswith("/v1/") for path in paths)
    assert not any(path.startswith(("/v1/login", "/v1/logout", "/v1/browser")) for path in paths)
    assert "/v1/rooms" in paths
    assert "/v1/events" in paths
    assert not any(path.startswith("/v1/login") for path in paths)
    assert not any(path.startswith("/v1/browser") for path in paths)
    assert "/v1/rooms/{room}/pm" not in paths
    assert "PublicationMessage" in spec["components"]["schemas"]
    assert "next_key" in spec["components"]["schemas"]["StatePage"]["properties"]
    assert "/v1/rooms/{room}/roles" not in paths
    publication = spec["paths"]["/v1/rooms/{room}/messages"]["post"]["requestBody"]["content"]["application/json"][
        "schema"
    ]
    assert "oneOf" in publication
    assert all(variant["allOf"][0] == {"$ref": "#/components/schemas/Publication"} for variant in publication["oneOf"])
    base = spec["components"]["schemas"]["Publication"]["properties"]
    assert base["body"]["minLength"] == 1
    assert base["recipients"]["maxItems"] == 16
    assert base["recipients"]["items"]["format"] == "uuid"
    assert any("pattern" in variant for variant in base["ref_key"].get("anyOf", []))
    keyed = publication["oneOf"][1]["allOf"][1]["properties"]["ref_key"]
    assert keyed == {"type": "string"}


def test_openapi_requires_bearer_security_and_documents_errors():
    spec = build_openapi()
    for item in spec["paths"].values():
        for operation in item.values():
            assert operation["security"] == [{"bearerAuth": []}]
    assert spec["components"]["securitySchemes"]["bearerAuth"]["scheme"] == "bearer"
    assert "Error" in spec["components"]["schemas"]
    for item in spec["paths"].values():
        for operation in item.values():
            assert "default" in operation["responses"]
            assert operation["responses"]["409"]["content"]["application/json"]["schema"] == {
                "$ref": "#/components/schemas/Error"
            }
    for item in spec["paths"].values():
        for operation in item.values():
            assert operation["responses"]["422"]["content"]["application/json"]["schema"] == {
                "$ref": "#/components/schemas/Error"
            }
    events = spec["paths"]["/v1/events"]["get"]
    assert "text/event-stream" in events["responses"]["200"]["content"]
    assert any(parameter["name"] == "Last-Event-ID" for parameter in events["parameters"])


def test_every_response_of_every_operation_declares_the_server_time_header():
    """One declaration under `components.headers`, and a reference to it from each response object, error or not."""
    spec = build_openapi()
    header = spec["components"]["headers"][SERVER_TIME_HEADER]
    claim = spec["paths"]["/v1/instance/deliveries/claim"]["post"]
    (expiry,) = [parameter for parameter in claim["parameters"] if parameter["name"] == EXPIRES_HEADER]
    # One constraint for both. What it admits is pinned against the parser, below.
    assert header["schema"] == expiry["schema"]
    assert header["schema"]["type"] == "string"
    reference = {"$ref": f"#/components/headers/{SERVER_TIME_HEADER}"}
    seen = set()
    for path, item in spec["paths"].items():
        for method, operation in item.items():
            for status, response in operation["responses"].items():
                assert response.get("headers", {}).get(SERVER_TIME_HEADER) == reference, (method, path, status)
                seen.add((method, path, status))
    # Not vacuous: success and error responses, and the event stream's own success response, were all visited.
    assert {status for _, _, status in seen} >= {"200", "401", "422", "503", "default"}
    assert ("get", "/v1/events", "200") in seen


def _parser_accepts(value: str) -> bool:
    try:
        epoch_ms(value)
    except ValueError:
        return False
    return True


def test_the_pattern_of_the_epoch_milliseconds_admits_exactly_what_the_parser_accepts():
    """A client reads the schema and the service parses with `epoch_ms`: both draw the line at the same value.

    The pattern is matched whole, as a JSON Schema engine matches it with the anchors it carries, so a trailing newline
    does not pass. The cases are the values around the maximum; the maximum with each digit changed to every other and
    the rest filled with 0 or 9, which reaches the edge of every alternative; and the shapes that `epoch_ms` refuses.
    """
    pattern = build_openapi()["components"]["headers"][SERVER_TIME_HEADER]["schema"]["pattern"]
    maximum = str(MAX_EPOCH_MS)
    assert maximum == "9007199254740991"  # 2**53 - 1, the largest integer that a JavaScript number holds exactly
    cases = {str(MAX_EPOCH_MS + offset) for offset in range(-12, 13)}
    for position in range(len(maximum)):
        for digit in "0123456789":
            for fill in "09":
                cases.add(maximum[:position] + digit + fill * (len(maximum) - position - 1))
    cases |= {
        "", "0", "7", "1700000000000", "0001700000000000", "999999999999999", "9999999999999999", "10000000000000000",
        "-1", "+5", " 5", "5\n", "1_0", "1e3", "1.5", "0x10", "12, 13", "١٢",
    }
    for value in sorted(cases):
        assert (re.fullmatch(pattern, value) is not None) == _parser_accepts(value), value
    # Not vacuous: the largest value is admitted, and the first one above it is not.
    assert re.fullmatch(pattern, maximum) is not None and _parser_accepts(maximum)
    first_refused = str(MAX_EPOCH_MS + 1)
    assert first_refused == "9007199254740992"
    assert re.fullmatch(pattern, first_refused) is None and not _parser_accepts(first_refused)


def test_static_openapi_snapshot_is_current():
    snapshot = Path(__file__).resolve().parents[1] / "docs" / "openapi.json"
    assert json.loads(snapshot.read_text()) == build_openapi()
