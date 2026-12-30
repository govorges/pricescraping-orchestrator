from __future__ import annotations

from flask import request


def int_arg(name: str, default: int, *, lo: int = 0, hi: int = 5000) -> int:
    """A query-string number clamped to a range; anything unparseable means the default."""
    value = request.args.get(name, type=int)
    return default if value is None else max(lo, min(value, hi))
