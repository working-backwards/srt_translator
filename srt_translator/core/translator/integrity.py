"""Integrity checks for model replies and protected-term (DNT) markers.

Pure functions and small data types. No I/O and no model calls.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

PH_RE = re.compile(r"__DNT_TERM_(\d+)__")

# Unicode-tolerant marker pattern (moved here from the removed SRTFixer): ASCII or
# full-width underscores, optional zero-width characters around the DNT/TERM join,
# and any Unicode digits (e.g. full-width) in the index. Group "idx" is the index.
_UNDERSCORE_CLASS = r"[_\uFF3F]"
_ZERO_WIDTH_CLASS = r"[\u200B\u200C\u200D\uFEFF]"
LOOSE_PH_RE = re.compile(
    _UNDERSCORE_CLASS
    + "{2}DNT"
    + _ZERO_WIDTH_CLASS
    + "*"
    + _UNDERSCORE_CLASS
    + "?"
    + _ZERO_WIDTH_CLASS
    + "*TERM"
    + _UNDERSCORE_CLASS
    + r"(?P<idx>\d+)"
    + _UNDERSCORE_CLASS
    + "{2}"
)


def normalize_markers(text: str) -> str:
    """Rewrite garbled markers (anything LOOSE_PH_RE matches) as canonical __DNT_TERM_n__.

    Canonical markers and all other text are left exactly as they are. Unicode
    digits in the index (e.g. full-width) become ASCII digits.
    """

    def _sub(match: re.Match[str]) -> str:
        found = match.group(0)
        # PH_RE's \d also matches full-width digits, so canonical means PH_RE *and* ASCII.
        if found.isascii() and PH_RE.fullmatch(found):
            return found
        idx = "".join(str(unicodedata.decimal(ch)) for ch in match.group("idx"))
        return f"__DNT_TERM_{idx}__"

    return LOOSE_PH_RE.sub(_sub, text or "")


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


MAX_INTEGRITY_RECOVERY_REQUESTS = 2


class IntegrityFailure(RuntimeError):
    """No usable, structurally valid translation could be produced for a file."""


@dataclass(frozen=True)
class MarkerFinding:
    kind: str  # "moved" | "missing" | "extra" | "unknown"
    marker: str  # placeholder index, e.g. "3" for __DNT_TERM_3__
    expected_at: int | None  # batch position whose source holds the occurrence
    found_at: int | None  # batch position whose reply holds it


def marker_counts(text: str) -> Counter[str]:
    return Counter(PH_RE.findall(text or ""))


def check_markers(src_items: list[str], tgt_items: list[str]) -> list[MarkerFinding]:
    """Compare marker occurrences per cue, counting multiplicity.

    Occurrences that left one cue and appeared in another are paired as "moved"
    (in order); the rest are "missing" or "extra". A marker absent from every
    source cue of the batch is "unknown".
    """
    src = [marker_counts(s) for s in src_items]
    tgt = [marker_counts(t) for t in tgt_items]
    src_total: Counter[str] = sum(src, Counter())
    tgt_total: Counter[str] = sum(tgt, Counter())
    findings: list[MarkerFinding] = []
    for marker in sorted(set(src_total) | set(tgt_total), key=int):
        if marker not in src_total:
            for pos, counts in enumerate(tgt):
                findings.extend(MarkerFinding("unknown", marker, None, pos) for _ in range(counts[marker]))
            continue
        short: list[int] = []
        surplus: list[int] = []
        for pos, (s_counts, t_counts) in enumerate(zip(src, tgt, strict=True)):
            delta = t_counts[marker] - s_counts[marker]
            short.extend([pos] * max(0, -delta))
            surplus.extend([pos] * max(0, delta))
        paired = min(len(short), len(surplus))
        findings.extend(MarkerFinding("moved", marker, short[i], surplus[i]) for i in range(paired))
        findings.extend(MarkerFinding("missing", marker, pos, None) for pos in short[paired:])
        findings.extend(MarkerFinding("extra", marker, None, pos) for pos in surplus[paired:])
    return findings


def batch_score(src_items: list[str], tgt_items: list[str], findings: list[MarkerFinding]) -> tuple[int, int]:
    """(missing + extra + unknown + empty cues, moved). Lower is better; (0, 0) is clean."""
    empties = sum(1 for s, t in zip(src_items, tgt_items, strict=True) if content_problem(t, s) == "empty")
    hard = sum(1 for f in findings if f.kind in ("missing", "extra", "unknown"))
    moved = sum(1 for f in findings if f.kind == "moved")
    return hard + empties, moved


def restore_supported(text: str, supported: set[str], index_to_term: dict[str, str]) -> str:
    """Replace markers with their terms, but only markers present in this batch's source."""

    def _sub(match: re.Match[str]) -> str:
        idx = match.group(1)
        return index_to_term[idx] if idx in supported and idx in index_to_term else match.group(0)

    return PH_RE.sub(_sub, text or "")


_REMOVABLE_RE = re.compile(r"( ?)__DNT_TERM_(\d+)__( ?)")
_NO_LEADING_SPACE = frozenset(".,;:!?\u3002\uff0c\uff1b\uff1a\uff01\uff1f\u3001\n")


def remove_unsupported(text: str, supported: set[str]) -> str:
    """Remove canonical markers whose index is not in `supported`.

    Only the text around each removed marker changes: the marker goes with one
    adjacent space (the preceding one if present, else the following one), a
    marker glued between two word characters leaves a single space, and no space
    is left at a line edge or before punctuation that followed the marker. Text
    that holds no removed marker is returned unchanged; the ends are stripped
    only when a removal touched one.
    """
    text = text or ""
    touched_end = False
    removed = False

    def _sub(match: re.Match[str]) -> str:
        nonlocal touched_end, removed
        pre, idx, post = match.group(1), match.group(2), match.group(3)
        if idx in supported:
            return match.group(0)
        removed = True
        start, end = match.start(), match.end()
        left = text[start - 1] if start > 0 else ""
        right = text[end] if end < len(text) else ""
        if start == 0 or end == len(text):
            touched_end = True
        at_line_start = left in ("", "\n")
        at_line_end = right in ("", "\n")
        if pre:
            # The preceding space goes; keep the following one unless it would
            # sit at a line edge.
            return "" if (not post or at_line_start or at_line_end) else post
        if post:
            # Attached to the previous word: keep the space unless it would sit
            # at a line edge or before punctuation.
            if at_line_start or left.isspace() or right in _NO_LEADING_SPACE or at_line_end:
                return ""
            return post
        return " " if left.isalnum() and right.isalnum() else ""

    out = _REMOVABLE_RE.sub(_sub, text)
    if not removed:
        return text
    return out.strip() if touched_end else out


def preprocessing_conflicts(dnt_only: str, preprocessed: str) -> list[str]:
    """Markers that DNT substitution alone produces but full preprocessing lost.

    `dnt_only` is the source with only DNT placeholders applied; `preprocessed` is
    the text actually sent (termbase replacement, then DNT placeholders).
    """
    expected = marker_counts(dnt_only)
    actual = marker_counts(preprocessed)
    return sorted((m for m in expected if actual[m] < expected[m]), key=int)


def describe_findings(findings: list[MarkerFinding], batch_ids: list[int], empty_positions: list[int]) -> str:
    """A short correction note for a recovery request, naming items by request id."""
    lines = ["A previous answer to this request was rejected:"]
    for f in findings:
        token = f"__DNT_TERM_{f.marker}__"
        if f.kind == "moved" and f.expected_at is not None and f.found_at is not None:
            lines.append(
                f"- {token} belongs in item {batch_ids[f.expected_at]} but was placed in item {batch_ids[f.found_at]}."
            )
        elif f.kind == "missing" and f.expected_at is not None:
            lines.append(f"- {token} is missing from item {batch_ids[f.expected_at]}.")
        elif f.kind == "extra" and f.found_at is not None:
            lines.append(f"- item {batch_ids[f.found_at]} has an extra {token}.")
        elif f.found_at is not None:
            lines.append(f"- item {batch_ids[f.found_at]} contains {token}, which is not in the input.")
    lines.extend(f"- item {batch_ids[pos]} was empty." for pos in empty_positions)
    lines.append(
        "Translate every item again. Keep each placeholder in the same item as in the input, "
        "exactly as many times as it appears there. Do not leave any item empty."
    )
    return "\n".join(lines)


@dataclass(frozen=True)
class ReviewItem:
    cue_id: int
    reason: str
    neighbours: tuple[int, ...] = ()
    evidence: str | None = None
    detail: str = ""

    def to_dict(self, *, file: str, language: str) -> dict[str, Any]:
        return {
            "file": file,
            "language": language,
            "cue_id": self.cue_id,
            "reason": self.reason,
            "neighbours": list(self.neighbours),
            "evidence": self.evidence,
            "detail": self.detail,
        }


@dataclass
class FileOutcome:
    status: str  # "clean" | "needs_review"
    review_items: list[ReviewItem] = field(default_factory=list)
    written_text: str = ""
