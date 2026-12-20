"""Strict codec for registry payloads; preserve corrupt evidence rather than repair it."""
import json
import math


class PayloadIntegrityError(ValueError):
    """A payload cannot be safely read or written."""


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise PayloadIntegrityError("duplicate payload key")
        result[key] = value
    return result


def _reject_constant(value):
    raise PayloadIntegrityError("non-finite payload number")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise PayloadIntegrityError("non-finite payload number")
    return number


def _validate(value):
    if not isinstance(value, dict):
        raise PayloadIntegrityError("payload must be an object")
    if "license_history" in value:
        history = value["license_history"]
        if not isinstance(history, list) or any(not isinstance(event, dict) for event in history):
            raise PayloadIntegrityError("invalid license history structure")
    return value


def decode_payload(raw):
    # SQL NULL is legacy absence; a present malformed value is not absence.
    if raw is None:
        return {}
    if not isinstance(raw, str):
        raise PayloadIntegrityError("payload must be JSON text")
    try:
        return _validate(json.loads(raw, object_pairs_hook=_unique_object,
                                    parse_constant=_reject_constant, parse_float=_finite_float))
    except (ValueError, RecursionError) as exc:
        raise PayloadIntegrityError("invalid registry payload; manual review required") from exc


def encode_payload(value):
    try:
        encoded = json.dumps(_validate(value), ensure_ascii=False, sort_keys=True, allow_nan=False)
        # The persisted value must also satisfy the same strict reader.
        decode_payload(encoded)
        return encoded
    except (TypeError, ValueError, RecursionError) as exc:
        raise PayloadIntegrityError("invalid registry payload; write refused") from exc
