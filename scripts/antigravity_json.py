"""Validate CLI settings before inferring local defaults or updating permissions."""

import json
from decimal import Decimal, InvalidOperation


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _number(text):
    value = float(text)
    try:
        if Decimal(str(value)) != Decimal(text):
            raise ValueError("lossy number")
    except InvalidOperation:
        raise ValueError("invalid number") from None
    return value


def settings_object(data):
    value = json.loads(data.decode("utf-8"), object_pairs_hook=_unique, parse_float=_number)
    if not isinstance(value, dict):
        raise ValueError("expected object")
    json.dumps(value, allow_nan=False)
    return value
