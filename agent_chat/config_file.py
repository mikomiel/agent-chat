"""Parse a JSON configuration file and say why it is refused, for the admin and the MCP configuration.

The reason is built from declared field names, their constraints and fixed text only. A value, or the name of an
unknown key, comes from the file and can be a secret.
"""

from __future__ import annotations

import json
from typing import TypeVar

from pydantic import BaseModel, ValidationError

ModelT = TypeVar("ModelT", bound=BaseModel)

# A pydantic error type -> the rule it broke. The placeholders take the constraint that the model declares.
_RULES = {
    "missing": "is required",
    "int_type": "must be an integer",
    "bool_type": "must be true or false",
    "string_type": "must be a string",
    "greater_than_equal": "must be at least {ge}",
    "less_than_equal": "must be at most {le}",
    "string_too_short": "must have a length of at least {min_length}",
    "string_too_long": "must have a length of at most {max_length}",
    "string_pattern_mismatch": "must match {pattern}",
}


class _DuplicateKey(ValueError):
    """Raised when a JSON object repeats a key."""


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    out: dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            raise _DuplicateKey
        out[key] = value
    return out


def parse_config(model: type[ModelT], raw: bytes) -> ModelT:
    """`raw` as a `model`. A refusal is a `ValueError` whose text names each refused field and its rule."""
    try:
        document = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except _DuplicateKey:
        raise ValueError("the file contains a duplicate key") from None
    except (ValueError, RecursionError):
        raise ValueError("the file is not valid JSON") from None
    if not isinstance(document, dict):
        raise ValueError("the file is not a JSON object")
    try:
        return model.model_validate(document)
    except ValidationError as error:
        reasons: list[str] = []
        for detail in error.errors(include_url=False, include_input=False):
            # An unknown key that holds a lone surrogate gives an error without a location.
            name = detail["loc"][0] if detail["loc"] else None
            if name not in model.model_fields:
                reasons.append("unknown field")
                continue
            if detail["type"] == "value_error":  # a validator of the model, whose text is fixed
                rule = str(detail["ctx"]["error"]).removeprefix(f"{name} ")
            else:
                rule = _RULES.get(detail["type"], "has an invalid value").format(**detail.get("ctx", {}))
            reasons.append(f"{name}: {rule}")
        raise ValueError("; ".join(dict.fromkeys(reasons))) from None
