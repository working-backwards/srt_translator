"""Integrity checks for model replies and protected-term (DNT) markers.

Pure functions and small data types. No I/O and no model calls.
"""

from __future__ import annotations

import json
import re
from typing import Any

PH_RE = re.compile(r"__DNT_TERM_(\d+)__")

# Exact replies (after trimming, case-insensitive) that mean the model produced no
# translation. Add entries only with evidence and a test.
SENTINELS = frozenset({"(none)"})

_SYMBOLS_ONLY = re.compile(r"[\W\d_]+")


class ReplyError(RuntimeError):
    """A model reply that cannot be accepted as a translation of the request."""

    KINDS = ("json_decode", "schema", "count", "id", "content")

    def __init__(self, kind: str, detail: str, raw: str = "") -> None:
        if kind not in self.KINDS:
            raise ValueError(f"unknown ReplyError kind: {kind}")
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.raw = raw


def content_problem(tgt: str, src: str) -> str | None:
    """Return why `tgt` is not an acceptable translation of `src`, or None.

    A blank source may have any target, including blank. Shortness alone is not a
    problem: legitimate Chinese is often much shorter than English.
    """
    s = (src or "").strip()
    t = (tgt or "").strip()
    if not s:
        return None
    if not t:
        return "empty"
    if t.casefold() in SENTINELS and t.casefold() != s.casefold():
        return "sentinel"
    if _SYMBOLS_ONLY.fullmatch(t) and t != s:
        return "symbols_only"
    return None


def _normalise_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdecimal():
        return int(value)
    return None


def parse_reply(content: str, requested_ids: list[int], src_items: list[str]) -> list[str]:
    """Validate a JSON translation reply and return the targets in request order.

    Raises ReplyError naming the first failed check: json_decode, schema, count, id, content.
    """
    try:
        data = json.loads(content)
    except (json.JSONDecodeError, TypeError) as exc:
        raise ReplyError("json_decode", str(exc), content or "") from None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        raise ReplyError("schema", "expected an object with an 'items' list", content)
    items = data["items"]
    if len(items) != len(requested_ids):
        raise ReplyError("count", f"expected {len(requested_ids)} items, got {len(items)}", content)
    targets: list[str] = []
    for pos, (obj, want) in enumerate(zip(items, requested_ids, strict=True)):
        if not isinstance(obj, dict) or not isinstance(obj.get("tgt"), str):
            raise ReplyError("schema", f"item {pos} is not an object with a string 'tgt'", content)
        if _normalise_id(obj.get("id")) != want:
            raise ReplyError("id", f"item {pos} has id {obj.get('id')!r}, expected {want}", content)
        targets.append(obj["tgt"])
    for pos, (tgt, src) in enumerate(zip(targets, src_items, strict=True)):
        problem = content_problem(tgt, src)
        if problem:
            raise ReplyError("content", f"item {pos} (id {requested_ids[pos]}): {problem}", content)
    return targets
