# Integrity: no silent loss of protected terms — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stop the translator from silently deleting protected (DNT) terms, accepting malformed replies, or reporting unresolved output as clean. Write usable output with a short, accurate list of the cues that still need a human.

**Architecture:** A new pure module, `core/translator/integrity.py`, validates every model reply (JSON, schema, count, IDs, content) and counts protected-term markers per cue. `translate_file` replaces marker deletion with at most two whole-batch recovery requests. It keeps the best structurally valid attempt and restores only source-supported markers, and returns a `FileOutcome` (`clean` / `needs_review`). It raises `IntegrityFailure` when no usable translation exists. `core/main.py` re-checks every saved SRT after the fixer and writes `needs_review.json` to the batch folder. API, CLI, GUI and the quality report all report the same outcome.

**Tech Stack:** Python 3.11+, pytest, ruff, PySide6 (GUI tests only). The OpenAI client is mocked in all tests.

## Global Constraints

- Agreed scope: section B1 of the owner's private scope document (2026-12-05, not in this repo). This plan implements B1 only.
- **Public repo:** tests and examples use synthetic text only. No course text, reviewer wording, real keys or paid calls.
- **Logging:** parameterized only, e.g. `logger.info("msg %s", val)`. No f-strings or `%` in logger calls.
- The core engine reads only `TranslationConfig`, never env vars or global settings.
- **Never strip a marker (see the owner decision below for invented markers).** Never splice text from different attempts into one batch. Never manufacture content.
- At most **2** whole-batch integrity recovery requests per batch (`MAX_INTEGRITY_RECOVERY_REQUESTS = 2`). No single-cue fallback in this release.
- **`needs_review`:** the SRT is written, and every flagged cue appears in `needs_review.json`. These files never go into `failed_languages`.
- **`failed`:** no usable translation means more than half of the cues with non-blank source are empty. Then raise `IntegrityFailure` and write no file.
- **`error_policy`:** under `STRICT`, any review item raises `IntegrityFailure`. `BOUNDED` and `DEV` produce `needs_review`. No policy deletes markers (see the owner decision below for invented markers).
- **Deferred, not in this PR:** an integrity manifest, the report-schema redesign, hashes, atomic writes, spend gating and the single-cue fallback.
- **Commit style:** conventional commits; end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- **Branch:** `fix/integrity-no-silent-loss`. Merge through a PR reviewed by the external reviewer.

Owner decision (2026-12-05): a marker whose name does not appear in the batch's source text is treated as invented. It is removed automatically and still listed in `needs_review.json` (`unknown_marker`). This includes a real protected name's marker that the model placed in a batch whose source never mentions that name, because restoring it would insert a name the speaker did not say. Markers of names present in the batch's source are never removed.

## File map

| File | Change |
|---|---|
| `srt_translator/core/translator/integrity.py` | **Create.** Reply validation, marker accounting, scoring, review/outcome types |
| `srt_translator/core/translator/evidence.py` | **Create.** Writes rejected replies and non-clean attempts as JSON |
| `srt_translator/core/final_check.py` | **Create.** Re-reads a saved SRT and compares it with the source and the written text |
| `srt_translator/prompts/translation.py` | Omit empty TERMINOLOGY; add `recovery_note`; remove the placeholder-fixer prompt |
| `srt_translator/prompts/__init__.py` | Drop the `build_placeholder_fixer_prompt` export |
| `srt_translator/core/translator/translator.py` | Use the validator; recovery; outcome; remove deletion, adjacent repair, dead tail retry, mid-batch empty retry, STRICT reformat |
| `srt_translator/core/main.py` | Collect outcomes, re-check saved files after the fixer, write `needs_review.json`, summary keys |
| `srt_translator/api.py` | Status `success` / `partial` / `failed` / `cancelled`; needs-review keys |
| `srt_translator/cli/app.py` | Status-based messages and exit codes (0 clean, 1 failure, 2 needs review) |
| `srt_translator/gui/utils/validation.py`, `gui/workers/translation_worker.py` | Show "N cues need review"; no "completed successfully" for an incomplete run |
| `srt_translator/report/compiler.py`, `presenters/eval_md/build.py`, `presenters/eval_html/build.py` | Never "ready to use" while cues need review |
| Tests | New `tests/test_integrity.py`, `tests/test_integrity_translate_file.py`, `tests/test_integrity_pipeline.py`; update snapshot, failed-language, retry-status and api-key-audit stubs; delete `tests/test_placeholders_validator.py` |

---

### Task 1: Reply validation (`integrity.py`, part 1)

**Files:**
- Create: `srt_translator/core/translator/integrity.py`
- Test: `tests/test_integrity.py`

**Interfaces:**
- Produces: `ReplyError(RuntimeError)` with `.kind` in `("json_decode","schema","count","id","content")`, `.detail: str`, `.raw: str`; `content_problem(tgt: str, src: str) -> str | None` (returns `"empty"`, `"sentinel"`, `"symbols_only"` or `None`); `parse_reply(content: str, requested_ids: list[int], src_items: list[str]) -> list[str]`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_integrity.py
import json

import pytest

from srt_translator.core.translator.integrity import ReplyError, content_problem, parse_reply


def _reply(items):
    return json.dumps({"items": items})


def test_parse_reply_returns_targets_in_order():
    content = _reply([{"id": 1, "tgt": "uno"}, {"id": 2, "tgt": "dos"}])
    assert parse_reply(content, [1, 2], ["one", "two"]) == ["uno", "dos"]


def test_parse_reply_accepts_decimal_string_ids():
    content = _reply([{"id": "7", "tgt": "siete"}])
    assert parse_reply(content, [7], ["seven"]) == ["siete"]


@pytest.mark.parametrize(
    ("content", "kind"),
    [
        ("not json", "json_decode"),
        (json.dumps([1, 2]), "schema"),
        (json.dumps({"items": "x"}), "schema"),
        (_reply([{"id": 1, "tgt": 3}]), "schema"),
        (_reply(["x"]), "schema"),
    ],
)
def test_parse_reply_classifies_malformed_replies(content, kind):
    with pytest.raises(ReplyError) as exc:
        parse_reply(content, [1], ["one"])
    assert exc.value.kind == kind


def test_parse_reply_count_mismatch_is_count_not_json():
    content = _reply([{"id": i, "tgt": f"t{i}"} for i in range(1, 8)])
    with pytest.raises(ReplyError) as exc:
        parse_reply(content, list(range(1, 9)), [f"s{i}" for i in range(1, 9)])
    assert exc.value.kind == "count"
    assert exc.value.raw == content


@pytest.mark.parametrize(
    "items",
    [
        [{"id": 2, "tgt": "b"}, {"id": 1, "tgt": "a"}],  # reversed
        [{"id": 1, "tgt": "a"}, {"id": 1, "tgt": "b"}],  # duplicate
        [{"id": 1, "tgt": "a"}, {"id": 9, "tgt": "b"}],  # unknown
        [{"id": True, "tgt": "a"}, {"id": 2, "tgt": "b"}],  # boolean
        [{"id": 1.0, "tgt": "a"}, {"id": 2, "tgt": "b"}],  # fractional type
        [{"tgt": "a"}, {"id": 2, "tgt": "b"}],  # missing id
    ],
)
def test_parse_reply_rejects_wrong_ids(items):
    with pytest.raises(ReplyError) as exc:
        parse_reply(_reply(items), [1, 2], ["one", "two"])
    assert exc.value.kind == "id"


def test_parse_reply_rejects_generated_sentinel():
    with pytest.raises(ReplyError) as exc:
        parse_reply(_reply([{"id": 1, "tgt": "(none)"}]), [1], ["to the details."])
    assert exc.value.kind == "content"


@pytest.mark.parametrize(
    ("tgt", "src", "expected"),
    [
        ("", "hello", "empty"),
        ("   ", "hello", "empty"),
        ("(None)", "hello", "sentinel"),
        ("(none)", "(none)", None),  # the source itself says (none)
        ("none of that", "hello", None),  # substring is fine
        ("…", "hello", "symbols_only"),
        ("2023.", "2023.", None),  # identity for non-linguistic source
        ("2023", "2023.", "symbols_only"),  # partial identity is still a failure
        ("", "", None),  # blank source may stay blank
        ("或", "or hundreds of customers", None),  # shortness is not a content failure
    ],
)
def test_content_problem(tgt, src, expected):
    assert content_problem(tgt, src) == expected
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `venv/bin/python -m pytest tests/test_integrity.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'srt_translator.core.translator.integrity'`

- [ ] **Step 3: Write the implementation**

```python
# srt_translator/core/translator/integrity.py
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
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `venv/bin/python -m pytest tests/test_integrity.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add srt_translator/core/translator/integrity.py tests/test_integrity.py
git commit -m "feat(integrity): validate model replies by kind (decode, schema, count, id, content)"
```

---

### Task 2: Marker accounting, scoring and outcome types (`integrity.py`, part 2)

**Files:**
- Modify: `srt_translator/core/translator/integrity.py` (append)
- Test: `tests/test_integrity.py` (append)

**Interfaces:**
- Consumes: `PH_RE`, `content_problem` (Task 1).
- Produces:
  - `MarkerFinding(kind: str, marker: str, expected_at: int | None, found_at: int | None)`, frozen. `kind` is one of `"moved"`, `"missing"`, `"extra"`, `"unknown"`; positions are indexes within the batch.
  - `marker_counts(text: str) -> Counter[str]`.
  - `check_markers(src_items: list[str], tgt_items: list[str]) -> list[MarkerFinding]`.
  - `batch_score(src_items, tgt_items, findings) -> tuple[int, int]`, meaning (missing + extra + unknown + empty cues, moved). Lower is better.
  - `restore_supported(text: str, supported: set[str], index_to_term: dict[str, str]) -> str`.
  - `preprocessing_conflicts(dnt_only: str, preprocessed: str) -> list[str]`.
  - `describe_findings(findings, batch_ids: list[int], empty_positions: list[int]) -> str`.
  - `ReviewItem(cue_id: int, reason: str, neighbours: tuple[int, ...] = (), evidence: str | None = None, detail: str = "")`, frozen, with `.to_dict(*, file: str, language: str) -> dict`.
  - `FileOutcome(status: str, review_items: list[ReviewItem], written_text: str)`.
  - `IntegrityFailure(RuntimeError)`.
  - `MAX_INTEGRITY_RECOVERY_REQUESTS = 2`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_integrity.py (append)
from srt_translator.core.translator.integrity import (
    MarkerFinding,
    ReviewItem,
    batch_score,
    check_markers,
    describe_findings,
    preprocessing_conflicts,
    restore_supported,
)

M0, M1 = "__DNT_TERM_0__", "__DNT_TERM_1__"


def test_check_markers_clean_batch_has_no_findings():
    assert check_markers([f"a {M0}", "b"], [f"x {M0}", "y"]) == []


def test_check_markers_reports_move_to_a_neighbour():
    findings = check_markers(["a", f"b {M0}"], [f"x {M0}", "y"])
    assert findings == [MarkerFinding("moved", "0", 1, 0)]


def test_check_markers_reports_move_two_cues_away():
    findings = check_markers(["a", "b", f"c {M0}"], [f"x {M0}", "y", "z"])
    assert findings == [MarkerFinding("moved", "0", 2, 0)]


def test_check_markers_counts_repeated_occurrences():
    # One of two copies lost: a set comparison would miss this.
    findings = check_markers([f"{M0} and {M0}"], [f"x {M0}"])
    assert findings == [MarkerFinding("missing", "0", 0, None)]


def test_check_markers_reports_extra_and_unknown():
    findings = check_markers([f"a {M0}"], [f"x {M0} {M0} __DNT_TERM_7__"])
    assert MarkerFinding("extra", "0", None, 0) in findings
    assert MarkerFinding("unknown", "7", None, 0) in findings


def test_missing_in_one_cue_balanced_by_extra_in_another_is_not_clean():
    findings = check_markers([f"a {M0}", f"b {M1}"], ["x", f"y {M1} {M0}"])
    assert findings  # reported as a move: never clean


def test_batch_score_orders_hard_findings_before_moves():
    src = ["a", f"b {M0}"]
    moved = [f"x {M0}", "y"]
    lost = ["x", "y"]
    assert batch_score(src, moved, check_markers(src, moved)) == (0, 1)
    assert batch_score(src, lost, check_markers(src, lost)) == (1, 0)
    assert batch_score(src, ["x", ""], check_markers(src, ["x", ""])) == (2, 0)  # missing + empty


def test_restore_supported_restores_only_source_supported_markers():
    text = f"{M0} y __DNT_TERM_5__ z __DNT_TERM_9__"
    out = restore_supported(text, {"0"}, {"0": "Acme", "5": "Zeta"})
    assert out == "Acme y __DNT_TERM_5__ z __DNT_TERM_9__"


def test_preprocessing_conflicts_detects_a_term_consumed_by_the_termbase():
    assert preprocessing_conflicts(f"the book {M0}", "the book Understanding 波动") == ["0"]
    assert preprocessing_conflicts(f"a {M0}", f"a {M0}") == []


def test_describe_findings_names_items_by_request_id():
    note = describe_findings([MarkerFinding("moved", "0", 1, 0)], [41, 42], [])
    assert "__DNT_TERM_0__ belongs in item 42 but was placed in item 41" in note
    assert "item 43" not in note
    assert "was empty" in describe_findings([], [41, 42], [1])


def test_review_item_to_dict():
    item = ReviewItem(42, "name_moved_in", (41,), "ev.json", "Acme belongs to cue 41")
    assert item.to_dict(file="es/a - ES.srt", language="es") == {
        "file": "es/a - ES.srt",
        "language": "es",
        "cue_id": 42,
        "reason": "name_moved_in",
        "neighbours": [41],
        "evidence": "ev.json",
        "detail": "Acme belongs to cue 41",
    }
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `venv/bin/python -m pytest tests/test_integrity.py -v`
Expected: FAIL with `ImportError: cannot import name 'MarkerFinding'`

- [ ] **Step 3: Write the implementation** (append to `integrity.py`; add `from collections import Counter` and `from dataclasses import dataclass, field` to the imports)

```python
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
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `venv/bin/python -m pytest tests/test_integrity.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add srt_translator/core/translator/integrity.py tests/test_integrity.py
git commit -m "feat(integrity): count protected-term markers per cue and score attempts"
```

---

### Task 3: Prompt — omit an empty glossary; add a recovery note

**Files:**
- Modify: `srt_translator/prompts/translation.py` (`build_translation_prompt`; delete `build_placeholder_fixer_prompt`)
- Modify: `srt_translator/prompts/__init__.py` (remove the fixer export)
- Test: `tests/test_prompts_snapshot.py`, `tests/test_termbase_glossary.py`

**Interfaces:**
- Produces: `build_translation_prompt(..., recovery_note: str = "")`. With the default, the prompt differs from today's only in the TERMINOLOGY lines.

- [ ] **Step 1: Write the failing tests** (append to `tests/test_termbase_glossary.py`)

```python
from srt_translator.prompts.translation import build_translation_prompt


def _prompt(**overrides):
    args = dict(
        target_lang="es",
        tone="neutral",
        tone_hint=None,
        termbase_block="(none)",
        rendered_items="1) hello",
        item_count=1,
    )
    args.update(overrides)
    return build_translation_prompt(**args)[1]


def test_empty_glossary_omits_terminology_section():
    user = _prompt()
    assert "TERMINOLOGY" not in user
    assert "(none)" not in user


def test_nonempty_glossary_keeps_terminology_section_without_none_instruction():
    user = _prompt(termbase_block="- hello → hola")
    assert "TERMINOLOGY:\nUse these business term mappings when present (source → target):\n- hello → hola" in user
    assert "(none)" not in user


def test_recovery_note_is_placed_before_input_items():
    user = _prompt(recovery_note="A previous answer to this request was rejected:")
    assert user.index("CORRECTION REQUIRED:") < user.index("INPUT ITEMS:")
    assert "CORRECTION REQUIRED" not in _prompt()
```

Also change the existing test `test_translator_gates_plural_endings_on_source_language` in the same file. Its `else` branch asserts `"(none)" in block`, but the section no longer exists. Replace its last five lines with:

```python
    user = prompts[0]
    if expected_line:
        block = user.split("TERMINOLOGY:", 1)[1].split("DNT PLACEHOLDERS:", 1)[0]
        assert expected_line in block
    else:
        assert "TERMINOLOGY:" not in user
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `venv/bin/python -m pytest tests/test_termbase_glossary.py -v`
Expected: the three new tests FAIL (`TypeError: ... unexpected keyword argument 'recovery_note'`, or "(none)" still present)

- [ ] **Step 3: Implement.** In `build_translation_prompt`:
  - Add the keyword parameter `recovery_note: str = ""`.
  - Before `user_prompt = …`, insert:

```python
    if termbase_block and termbase_block != "(none)":
        terminology_section = (
            "TERMINOLOGY:\n"
            "Use these business term mappings when present (source → target):\n"
            f"{termbase_block}\n\n"
        )
    else:
        terminology_section = ""
    recovery_section = f"CORRECTION REQUIRED:\n{recovery_note}\n\n" if recovery_note else ""
```

  - In the f-string, replace these three lines and the blank line after them:

```
TERMINOLOGY:
Use these business term mappings when present (source → target). If "(none)", ignore:
{termbase_block}

```

  with the single line `{terminology_section}DNT PLACEHOLDERS:`. The original `DNT PLACEHOLDERS:` line merges into it, so that line must not be duplicated.
  - Replace the line `INPUT ITEMS:` with `{recovery_section}INPUT ITEMS:`.
  - Delete the function `build_placeholder_fixer_prompt` and remove it from `prompts/__init__.py` (import line and `__all__`).

- [ ] **Step 4: Update the snapshot.** In `tests/test_prompts_snapshot.py`, change the expected user prompt line `Use these business term mappings when present (source → target). If "(none)", ignore:` to `Use these business term mappings when present (source → target):`. The snapshot's termbase matches its source, so the section is still present.

Run: `venv/bin/python -m pytest tests/test_termbase_glossary.py tests/test_prompts_snapshot.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add srt_translator/prompts tests/test_termbase_glossary.py tests/test_prompts_snapshot.py
git commit -m "fix(prompt): omit empty glossary and its '(none)' instruction; add recovery note"
```

---

### Task 4: Validate every reply in `_translate_batch_json`; record evidence; no probe for validation failures

**Files:**
- Create: `srt_translator/core/translator/evidence.py`
- Modify: `srt_translator/core/translator/translator.py` (`__init__`, `_translate_batch_json` :985–1259, shape-lock success branch :1498–1517)
- Test: `tests/test_integrity_translate_file.py`

**Interfaces:**
- Consumes: `parse_reply`, `ReplyError`, `content_problem` (Task 1); prompt `recovery_note` (Task 3).
- Produces:
  - `EvidenceRecorder(root: Path)` with `.record(label: str, payload: dict) -> str`. A failed write raises `OSError`.
  - `SRTTranslator._evidence: EvidenceRecorder | None`.
  - `SRTTranslator._record_evidence(label: str, payload: dict) -> str | None`.
  - `_translate_batch_json(..., recovery_note: str = "")` returns `[{"id": int, "tgt": str}]` only after `parse_reply` passes, and raises `ReplyError` otherwise.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_integrity_translate_file.py
import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from srt_translator.core.config.language_config import LanguageConfig
from srt_translator.core.translator.evidence import EvidenceRecorder
from srt_translator.core.translator.integrity import ReplyError
from srt_translator.core.translator.translator import SRTTranslator


def _lang_config() -> LanguageConfig:
    return LanguageConfig(
        {
            "policy_defaults": {"target_batch_size": 5, "max_batch_size": 10, "allow_placeholder_apostrophe": True},
            "languages": {"es": {"name": "Spanish", "cps_cap": 40}},
        }
    )


def make_translator(*, dnt=(), termbase=None, policy="BOUNDED") -> SRTTranslator:
    return SRTTranslator(
        dnt_terms=list(dnt),
        termbase=termbase or {},
        api_key="sk-test",
        logger=logging.getLogger("test.integrity"),
        translation_model_name="gpt-4o-mini",
        batch_size=5,
        error_policy=policy,
        language_config=_lang_config(),
    )


def scripted_client(replies: list[str]):
    """Fake OpenAI client returning `replies` in order; records every call."""
    calls: list[dict] = []

    def create(**kwargs):
        calls.append(kwargs)
        content = replies.pop(0)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), calls


def reply(*targets: str, ids=None) -> str:
    ids = ids or list(range(1, len(targets) + 1))
    return json.dumps({"items": [{"id": i, "tgt": t} for i, t in zip(ids, targets, strict=True)]})


def test_count_mismatch_raises_count_error_without_probe(tmp_path):
    t = make_translator()
    t._evidence = EvidenceRecorder(tmp_path / "ev")
    t.client, calls = scripted_client([reply("uno")])  # 1 item for 2 inputs
    with pytest.raises(ReplyError) as exc:
        t._translate_batch_json(src_items=["one", "two"], target_lang="es", termbase={}, batch_ids=[1, 2])
    assert exc.value.kind == "count"
    assert len(calls) == 1  # no paid diagnostic probe
    saved = list((tmp_path / "ev").glob("*.json"))
    assert len(saved) == 1
    record = json.loads(saved[0].read_text(encoding="utf-8"))
    assert record["kind"] == "count" and record["raw_reply"] == reply("uno")


def test_reversed_ids_are_rejected(tmp_path):
    t = make_translator()
    t.client, _ = scripted_client([reply("dos", "uno", ids=[2, 1])])
    with pytest.raises(ReplyError) as exc:
        t._translate_batch_json(src_items=["one", "two"], target_lang="es", termbase={}, batch_ids=[1, 2])
    assert exc.value.kind == "id"


def test_sentinel_reply_is_rejected():
    t = make_translator()
    t.client, _ = scripted_client([reply("(none)")])
    with pytest.raises(ReplyError) as exc:
        t._translate_batch_json(src_items=["to the details."], target_lang="es", termbase={}, batch_ids=[1])
    assert exc.value.kind == "content"


def test_recovery_note_reaches_the_prompt():
    t = make_translator()
    t.client, calls = scripted_client([reply("uno")])
    t._translate_batch_json(
        src_items=["one"], target_lang="es", termbase={}, batch_ids=[1], recovery_note="Fix item 1."
    )
    assert "CORRECTION REQUIRED:\nFix item 1." in calls[0]["messages"][1]["content"]
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `venv/bin/python -m pytest tests/test_integrity_translate_file.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'srt_translator.core.translator.evidence'`

- [ ] **Step 3: Create `evidence.py`**

```python
# srt_translator/core/translator/evidence.py
"""Writes rejected model replies and non-clean attempts as JSON run artifacts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class EvidenceRecorder:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._count = 0

    def record(self, label: str, payload: dict[str, Any]) -> str:
        """Write one evidence file and return its path. Raises OSError on failure."""
        self.root.mkdir(parents=True, exist_ok=True)
        self._count += 1
        path = self.root / f"{self._count:04d}-{label}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return str(path)
```

- [ ] **Step 4: Modify `translator.py`**
  - **Imports.** Add `from srt_translator.core.translator.evidence import EvidenceRecorder` and `from srt_translator.core.translator.integrity import ReplyError, content_problem, parse_reply`.
  - **`__init__`.** After `self.stop_check = stop_check`, add `self._evidence: EvidenceRecorder | None = None`.
  - **New method** on `SRTTranslator`:

```python
    def _record_evidence(self, label: str, payload: dict[str, Any]) -> str | None:
        """Save evidence when a recorder is set. A write failure propagates (visible failure)."""
        if self._evidence is None:
            return None
        return self._evidence.record(label, payload)
```

  - **`_translate_batch_json`:**
    - Add the parameter `recovery_note: str = ""` and pass `recovery_note=recovery_note` to `build_translation_prompt`.
    - Replace everything from `try:` / `data = json.loads(content)` (:1143) to the end of the method (:1259) with the block below. It keeps the advisory checks, now after validation. It keeps the existing budgeted probe and single-item string fallback, but only for `json_decode`, and it validates the fallback text.

```python
        try:
            targets = parse_reply(content, list(batch_ids), list(src_items))
        except ReplyError as err:
            evidence = self._record_evidence(
                "rejected-reply",
                {
                    "kind": err.kind,
                    "detail": err.detail,
                    "ids": list(batch_ids),
                    "source_items": list(src_items),
                    "raw_reply": content,
                },
            )
            self.logger.warning(
                "Rejected model reply (%s): %s [evidence: %s]", err.kind, err.detail, evidence or "-"
            )
            if err.kind == "json_decode":
                self._probe_malformed_json(content=content, src_items=src_items, batch_ids=batch_ids, target_lang=target_lang)
                if len(src_items) == 1:
                    try:
                        fallback_txt = self._translate_single_string_fallback(
                            _src_text=src_items[0], target_lang=target_lang, termbase_block=termbase_block
                        )
                    except Exception as fallback_ex:
                        self.logger.debug("Plain-string fallback failed: %s", fallback_ex)
                    else:
                        if content_problem(fallback_txt, src_items[0]) is None:
                            return [{"id": batch_ids[0], "tgt": fallback_txt}]
            raise

        norm = [{"id": i, "tgt": t} for i, t in zip(batch_ids, targets, strict=True)]
        bad = []
        for i, (src, tgt) in enumerate(zip(src_items, targets, strict=True)):
            if not tgt:
                continue
            if looks_like_repetitive_loop(tgt):
                bad.append((i, "repetitive_loop"))
                continue
            if estimate_tokens(tgt) < MIN_TRANSLATION_TOKEN_RATIO * max(1, estimate_tokens(src or "")):
                bad.append((i, "under_ratio"))
            if estimate_tokens(tgt) >= MAX_TRANSLATION_TOKEN_RATIO * max(1, estimate_tokens(src or "")):
                bad.append((i, "oversize_ratio"))
        if bad:
            self.logger.debug("Degenerate outputs detected (lang=%s, ids=%s, bad=%s)", target_lang, batch_ids, bad)
        return norm
```

  - **`_probe_malformed_json`.** Move the body of the old `except Exception:` diagnostics block (old :1201–1235, the `try:` that builds `payload_text` and calls `probe_malformed_json_with_translator`) into a new method, unchanged except for its inputs:

```python
    def _probe_malformed_json(
        self, *, content: str, src_items: list[str], batch_ids: list[int], target_lang: str
    ) -> None:
        """Budgeted advisory probe for undecodable JSON only (never for validation failures)."""
        try:
            hint_class = "repetitive_token_loop" if looks_like_repetitive_loop(content or "") else "unknown"
            file_base = "?"
            if isinstance(self.logger, logging.LoggerAdapter):
                extra_map = cast(Mapping[str, object], getattr(self.logger, "extra", {}))
                file_base = str(extra_map.get("file", "?"))
            source_text = "\n".join([f"{i + 1}) {src}" for i, src in enumerate(src_items)])
            probe_malformed_json_with_translator(
                translator=self,
                budget=self._probe_budget,
                file_base=file_base,
                lang=target_lang,
                batch_ids=batch_ids[:DIAG_MAX_PROBE_BATCH_IDS],
                raw_excerpt=(content or "")[:DIAG_RESPONSE_PREVIEW_CHARS],
                hint_class=hint_class,
                source_text=source_text,
            )
        except Exception as diag_ex:
            self.logger.debug("Diagnostics capture skipped: %s", diag_ex)
```

  - **Shape-lock success branch** (:1498–1517). Validation now happens inside `_translate_batch_json`. Replace the count check and the per-item `_is_invalid_translation` loop with:

```python
                items = self._translate_batch_json(
                    src_items=seg_src,
                    target_lang=target_lang,
                    termbase=termbase,
                    batch_ids=seg_ids,
                    strict=strict,
                )
                for offset, obj in enumerate(items):
                    results[start + offset] = {"id": obj["id"], "tgt": obj["tgt"]}
```

  (`ReplyError` is a `RuntimeError`, so the existing `except Exception` branch still splits and retries. Keep `_is_invalid_translation`; its own tests still use it.)

- [ ] **Step 5: Run the tests**

Run: `venv/bin/python -m pytest tests/test_integrity_translate_file.py tests/test_translation_retry_status.py tests/test_invalid_translation_validator.py tests/test_termbase_glossary.py tests/test_prompts_snapshot.py -v`
Expected: all PASS

- [ ] **Step 6: Commit**

```bash
git add srt_translator/core/translator/evidence.py srt_translator/core/translator/translator.py tests/test_integrity_translate_file.py
git commit -m "fix(translator): validate replies before use, save rejected replies, probe only undecodable JSON"
```

---

### Task 5: `translate_file`: recovery without deletion, best attempt, outcome

**Files:**
- Modify: `srt_translator/core/translator/translator.py` (`translate_file` :798–981; delete `_validate_and_repair_placeholders`, `_handle_mid_batch_empty_retries`, `_repair_adjacent_placeholder_drift`, `_reformat_fix_placeholders`, `strip_invented_placeholders`, `validate_placeholders_pair`, `_extract_ph_ids`, and the `deferred_tail_retry` block)
- Delete: `tests/test_placeholders_validator.py` (covered by `check_markers` tests in Task 2)
- Test: `tests/test_integrity_translate_file.py` (append)

**Interfaces:**
- Consumes: Tasks 1, 2 and 4.
- Produces:
  - `translate_file(*, input_filepath, output_filepath, target_lang, evidence_dir: str | None = None) -> FileOutcome`. It raises `IntegrityFailure` when there is no usable output, or when the policy is `STRICT` and any review item exists.
  - Review reasons: `name_moved_out`, `name_moved_in`, `name_missing`, `name_extra`, `unknown_marker`, `empty_after_retries`, `preprocessing_conflict`.

- [ ] **Step 1: Write the failing tests** (append)

```python
from srt_translator.core.translator.integrity import FileOutcome, IntegrityFailure

SRT3 = (
    "1\n00:00:01,000 --> 00:00:02,000\nWe tried hard\n\n"
    "2\n00:00:02,000 --> 00:00:03,000\nto reach\n\n"
    "3\n00:00:03,000 --> 00:00:04,000\nAcme customers.\n"
)
M = "__DNT_TERM_0__"


def run_file(tmp_path, replies, *, dnt=("Acme",), termbase=None, policy="BOUNDED", srt=SRT3):
    src = tmp_path / "in.srt"
    src.write_text(srt, encoding="utf-8")
    out = tmp_path / "out.srt"
    t = make_translator(dnt=dnt, termbase=termbase, policy=policy)
    t.client, calls = scripted_client(replies)
    outcome = t.translate_file(
        input_filepath=str(src), output_filepath=str(out), target_lang="es", evidence_dir=str(tmp_path / "ev")
    )
    return outcome, out, calls


def test_clean_batch_needs_no_recovery(tmp_path):
    outcome, out, calls = run_file(tmp_path, [reply("Intentamos", "llegar a", f"clientes de {M}.")])
    assert isinstance(outcome, FileOutcome) and outcome.status == "clean" and outcome.review_items == []
    assert len(calls) == 1
    assert "clientes de Acme." in out.read_text(encoding="utf-8")


def test_moved_name_is_restored_where_placed_and_both_cues_flagged(tmp_path):
    moved = reply("Intentamos", f"llegar a los clientes de {M}", "también.")
    outcome, out, calls = run_file(tmp_path, [moved, moved, moved])
    assert len(calls) == 3  # first attempt + 2 recovery requests
    assert outcome.status == "needs_review"
    reasons = {(i.cue_id, i.reason) for i in outcome.review_items}
    assert reasons == {(3, "name_moved_out"), (2, "name_moved_in")}
    text = out.read_text(encoding="utf-8")
    assert "llegar a los clientes de Acme" in text  # never deleted
    assert "__DNT_TERM_" not in text


def test_recovery_that_fixes_the_batch_makes_it_clean(tmp_path):
    moved = reply("Intentamos", f"llegar a los clientes de {M}", "también.")
    fixed = reply("Intentamos", "llegar a", f"clientes de {M}.")
    outcome, _, calls = run_file(tmp_path, [moved, fixed])
    assert outcome.status == "clean" and len(calls) == 2


def test_worse_recovery_does_not_replace_better_attempt(tmp_path):
    moved = reply("Intentamos", f"llegar a los clientes de {M}", "también.")
    lost = reply("Intentamos", "llegar a", "clientes.")
    outcome, out, _ = run_file(tmp_path, [moved, lost, lost])
    assert {i.reason for i in outcome.review_items} == {"name_moved_out", "name_moved_in"}
    assert "Acme" in out.read_text(encoding="utf-8")


def test_one_of_two_repeated_names_lost_is_flagged(tmp_path):
    srt = "1\n00:00:01,000 --> 00:00:02,000\nAcme beat Acme.\n"
    once = reply(f"{M} venció.")
    outcome, _, _ = run_file(tmp_path, [once, once, once], srt=srt)
    assert [(i.cue_id, i.reason) for i in outcome.review_items] == [(1, "name_missing")]


def test_unknown_marker_is_left_visible_and_flagged(tmp_path):
    bad = reply("Intentamos", "llegar a", f"clientes de {M} __DNT_TERM_7__.")
    outcome, out, _ = run_file(tmp_path, [bad, bad, bad])
    assert (3, "unknown_marker") in {(i.cue_id, i.reason) for i in outcome.review_items}
    assert "__DNT_TERM_7__" in out.read_text(encoding="utf-8")


def test_isolated_empty_cue_after_retries_is_written_and_flagged(tmp_path, monkeypatch):
    t_replies = [reply("Intentamos", "", f"clientes de {M}.")] * 2  # recovery replies are rejected (content)
    src = tmp_path / "in.srt"
    src.write_text(SRT3, encoding="utf-8")
    t = make_translator(dnt=("Acme",))
    t.client, calls = scripted_client(list(t_replies))
    monkeypatch.setattr(t, "_translate_batch_and_extract", lambda **kw: ["Intentamos", "", f"clientes de {M}."])
    outcome = t.translate_file(
        input_filepath=str(src), output_filepath=str(tmp_path / "o.srt"), target_lang="es",
        evidence_dir=str(tmp_path / "ev"),
    )
    assert [(i.cue_id, i.reason) for i in outcome.review_items] == [(2, "empty_after_retries")]
    assert len(calls) == 2


def test_mostly_empty_file_is_a_failure(tmp_path, monkeypatch):
    src = tmp_path / "in.srt"
    src.write_text(SRT3, encoding="utf-8")
    t = make_translator(dnt=("Acme",))
    t.client, _ = scripted_client([reply("", "", "")] * 2)
    monkeypatch.setattr(t, "_translate_batch_and_extract", lambda **kw: ["", "", ""])
    with pytest.raises(IntegrityFailure):
        t.translate_file(
            input_filepath=str(src), output_filepath=str(tmp_path / "o.srt"), target_lang="es",
            evidence_dir=str(tmp_path / "ev"),
        )
    assert not (tmp_path / "o.srt").exists()


def test_strict_policy_fails_on_any_review_item(tmp_path):
    moved = reply("Intentamos", f"llegar a los clientes de {M}", "también.")
    with pytest.raises(IntegrityFailure):
        run_file(tmp_path, [moved, moved, moved], policy="STRICT")


def test_termbase_consuming_a_protected_term_is_flagged(tmp_path):
    srt = "1\n00:00:01,000 --> 00:00:02,000\nRead Understanding Variation today.\n"
    outcome, _, _ = run_file(
        tmp_path,
        [reply("Lee Understanding 波动 hoy.")],
        dnt=("Understanding Variation",),
        termbase={"variation": "波动"},
        srt=srt,
    )
    assert [(i.cue_id, i.reason) for i in outcome.review_items] == [(1, "preprocessing_conflict")]
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `venv/bin/python -m pytest tests/test_integrity_translate_file.py -v`
Expected: the new tests FAIL (`translate_file() got an unexpected keyword argument 'evidence_dir'`, or the return value is `None`)

- [ ] **Step 3: Implement.** In `translator.py`:
  - Extend the integrity import to `FileOutcome, IntegrityFailure, MAX_INTEGRITY_RECOVERY_REQUESTS, MarkerFinding, ReviewItem, batch_score, check_markers, describe_findings, marker_counts, preprocessing_conflicts, restore_supported`. Add `from collections import Counter`, `from dataclasses import asdict` and `from pathlib import Path` if missing.
  - Delete the functions and methods listed under **Files**, the `deferred_tail_retry` state and block (:827–908), and the now-unused `TR_PLACEHOLDER_APOS_RE` and `build_placeholder_fixer_prompt` imports. Ruff flags any leftovers.
  - Replace `translate_file` with:

```python
    def translate_file(
        self,
        *,
        input_filepath: str,
        output_filepath: str,
        target_lang: str,
        evidence_dir: str | None = None,
    ) -> FileOutcome:
        self._consecutive_decode_failures = 0
        file_logger = self._setup_file_logging(input_filepath, target_lang)
        file_logger.info(
            "Using subtitle-based translation system for %s → %s",
            os.path.basename(input_filepath),
            target_lang,
        )
        src_subs = _load_and_parse_file(input_filepath)
        self.logger.info("Processing %d subtitles for %s", len(src_subs), os.path.basename(input_filepath))

        out_path = Path(output_filepath)
        self._evidence = EvidenceRecorder(
            Path(evidence_dir) if evidence_dir else out_path.parent / f"{out_path.stem}.integrity"
        )
        index_to_term = {
            PH_RE.search(ph).group(1): term  # type: ignore[union-attr]
            for term, ph in self.term_handler.placeholder_map.items()
        }
        order = [s.idx for s in src_subs]
        position = {cue_id: i for i, cue_id in enumerate(order)}

        def neighbours(cue_id: int) -> tuple[int, ...]:
            i = position[cue_id]
            return tuple(order[j] for j in (i - 1, i + 1) if 0 <= j < len(order))

        batches = self._create_batches_with_logging(src_subs, target_lang, file_logger)
        cps_cap = self.language_config.get_cps_cap(target_lang)
        all_tgt_subs: list[Subtitle] = []
        review: list[ReviewItem] = []

        for bi, batch in enumerate(batches, start=1):
            if self.stop_check is not None and self.stop_check():
                file_logger.info(
                    "Translation cancelled during batch processing (file=%s lang=%s batch=%s/%s)",
                    os.path.basename(input_filepath),
                    target_lang,
                    bi,
                    len(batches),
                )
                raise TranslationCancelledError("Translation cancelled by user")
            batch_logger = logging.LoggerAdapter(file_logger, {"batch": bi, "ids": [s.idx for s in batch]})
            ids = [s.idx for s in batch]
            batch_logger.info(
                "Batch %d/%d: processing %d subtitles (file=%s ids=%s)",
                bi,
                len(batches),
                len(batch),
                os.path.basename(input_filepath),
                ids,
            )
            src_items = [self.term_handler.apply_all(s.text) for s in batch]
            for sub, prepared in zip(batch, src_items, strict=True):
                lost = preprocessing_conflicts(self.term_handler.apply_dnt_placeholders(sub.text), prepared)
                if lost:
                    names = ", ".join(index_to_term.get(m, m) for m in lost)
                    batch_logger.warning("Termbase replaced protected term(s) in cue %s: %s", sub.idx, names)
                    review.append(
                        ReviewItem(sub.idx, "preprocessing_conflict", neighbours(sub.idx), None,
                                   f"termbase replaced protected term(s): {names}")
                    )
            file_logger.debug(
                "Sending batch %d/%d to AI (lang=%s):\n%s",
                bi,
                len(batches),
                target_lang,
                "\n".join([f"  {i}: {text}" for i, text in enumerate(src_items)]),
            )
            first = self._translate_batch_and_extract(
                src_items=src_items, batch_ids=ids, target_lang=target_lang, batch_logger=batch_logger
            )
            best, findings, evidence = self._recover_batch(
                src_items=src_items, tgt_texts=first, batch_ids=ids, target_lang=target_lang, logger=batch_logger
            )
            review.extend(self._review_items(batch, src_items, best, findings, evidence, index_to_term, neighbours))
            supported = set(sum((marker_counts(s) for s in src_items), Counter()))
            restored = [restore_supported(t, supported, index_to_term) for t in best]
            all_tgt_subs.extend(
                _format_and_append_subtitles(batch=batch, tgt_texts=restored, target_lang=target_lang, cps_cap=cps_cap)
            )

        linguistic = [(s, t) for s, t in zip(src_subs, all_tgt_subs, strict=True) if s.text.strip()]
        empty = sum(1 for _s, t in linguistic if not t.text.strip())
        if linguistic and empty * 2 > len(linguistic):
            raise IntegrityFailure(f"no usable translation: {empty} of {len(linguistic)} cues are empty")
        if review and self.error_policy == "STRICT":
            raise IntegrityFailure(f"{len(review)} cue(s) need review and error_policy is STRICT")

        out_text = render_srt(all_tgt_subs)
        with open(output_filepath, "w", encoding="utf-8") as f:
            f.write(out_text)
        status = "needs_review" if review else "clean"
        file_logger.info(
            "Subtitle-based translation completed for %s (%s, %d cue(s) need review)",
            os.path.basename(input_filepath),
            status,
            len(review),
        )
        return FileOutcome(status=status, review_items=review, written_text=out_text)

    def _recover_batch(
        self,
        *,
        src_items: list[str],
        tgt_texts: list[str],
        batch_ids: list[int],
        target_lang: str,
        logger: LoggerLike,
    ) -> tuple[list[str], list[MarkerFinding], str | None]:
        """Up to MAX_INTEGRITY_RECOVERY_REQUESTS whole-batch retries; keep the best attempt intact."""
        best = list(tgt_texts)
        best_findings = check_markers(src_items, best)
        best_score = batch_score(src_items, best, best_findings)
        if best_score == (0, 0):
            return best, best_findings, None
        evidence = self._record_evidence(
            "non-clean-attempt",
            {"attempt": 0, "ids": batch_ids, "source_items": src_items, "targets": best,
             "findings": [asdict(f) for f in best_findings], "score": list(best_score)},
        )
        for attempt in range(1, MAX_INTEGRITY_RECOVERY_REQUESTS + 1):
            if self.stop_check is not None and self.stop_check():
                raise TranslationCancelledError("Translation cancelled by user")
            empty_positions = [i for i, (s, t) in enumerate(zip(src_items, best, strict=True))
                               if s.strip() and not t.strip()]
            note = describe_findings(best_findings, batch_ids, empty_positions)
            try:
                items = self._translate_batch_json(
                    src_items=src_items,
                    target_lang=target_lang,
                    termbase=self.termbase,
                    batch_ids=batch_ids,
                    recovery_note=note,
                )
            except ReplyError:
                continue  # already saved as evidence; counts as an attempt
            candidate = [it["tgt"] for it in items]
            cand_findings = check_markers(src_items, candidate)
            cand_score = batch_score(src_items, candidate, cand_findings)
            self._record_evidence(
                "recovery-attempt",
                {"attempt": attempt, "ids": batch_ids, "targets": candidate,
                 "findings": [asdict(f) for f in cand_findings], "score": list(cand_score)},
            )
            if cand_score < best_score:
                best, best_findings, best_score = candidate, cand_findings, cand_score
            if best_score == (0, 0):
                break
        if best_score != (0, 0):
            logger.warning(
                "Batch %s still needs review after %d recovery request(s): score=%s [evidence: %s]",
                batch_ids,
                MAX_INTEGRITY_RECOVERY_REQUESTS,
                best_score,
                evidence or "-",
            )
        return best, best_findings, evidence

    @staticmethod
    def _review_items(
        batch: list[Subtitle],
        src_items: list[str],
        tgt_texts: list[str],
        findings: list[MarkerFinding],
        evidence: str | None,
        index_to_term: dict[str, str],
        neighbours: Callable[[int], tuple[int, ...]],
    ) -> list[ReviewItem]:
        ids = [s.idx for s in batch]
        items: list[ReviewItem] = []
        for f in findings:
            term = index_to_term.get(f.marker, f"__DNT_TERM_{f.marker}__")
            if f.kind == "moved" and f.expected_at is not None and f.found_at is not None:
                src_id, dst_id = ids[f.expected_at], ids[f.found_at]
                items.append(ReviewItem(src_id, "name_moved_out", (dst_id,), evidence, f"{term} moved to cue {dst_id}"))
                items.append(ReviewItem(dst_id, "name_moved_in", (src_id,), evidence, f"{term} belongs to cue {src_id}"))
            elif f.kind == "missing" and f.expected_at is not None:
                cue = ids[f.expected_at]
                items.append(ReviewItem(cue, "name_missing", neighbours(cue), evidence, f"{term} is missing"))
            elif f.kind == "extra" and f.found_at is not None:
                cue = ids[f.found_at]
                items.append(ReviewItem(cue, "name_extra", neighbours(cue), evidence, f"extra {term}"))
            elif f.found_at is not None:
                cue = ids[f.found_at]
                items.append(ReviewItem(cue, "unknown_marker", neighbours(cue), evidence,
                                        f"__DNT_TERM_{f.marker}__ is not in the source; left as is"))
        for sub, src, tgt in zip(batch, src_items, tgt_texts, strict=True):
            if src.strip() and not tgt.strip():
                items.append(ReviewItem(sub.idx, "empty_after_retries", neighbours(sub.idx), evidence, ""))
        return items
```

- [ ] **Step 4: Run the tests**

Run: `git rm tests/test_placeholders_validator.py && venv/bin/python -m pytest tests/test_integrity.py tests/test_integrity_translate_file.py tests/test_golden_srt.py tests/test_translation_retry_status.py -v`
Expected: all PASS. The golden tests' echo client returns markers unchanged, so their outputs are clean.

- [ ] **Step 5: Commit**

```bash
git add -A srt_translator/core/translator/translator.py tests/test_integrity_translate_file.py tests/test_placeholders_validator.py
git commit -m "fix(translator): never delete protected terms; bounded whole-batch recovery and per-file outcome"
```

---

### Task 6: Orchestrator — final saved-file check and `needs_review.json`

**Files:**
- Create: `srt_translator/core/final_check.py`
- Modify: `srt_translator/core/main.py` (translate loop :177–197, after fixer :358–372, summary :374–400)
- Modify test stubs: `tests/test_failed_languages_translation.py`, `tests/test_translation_retry_status.py`, `tests/test_api_key_audit.py`. Their `translate_file` stubs must accept `**_` extra kwargs, write a valid SRT copy of the input and return a `FileOutcome`.
- Test: `tests/test_integrity_pipeline.py`

**Interfaces:**
- Consumes: `FileOutcome`, `ReviewItem`, `PH_RE` (Task 2); `translate_file(..., evidence_dir=...)` (Task 5).
- Produces:
  - `verify_saved_file(saved: Path, source: Path, written_text: str) -> tuple[bool, list[ReviewItem]]`, which returns `False` on a structural mismatch.
  - Summary keys `needs_review_count: int`, `needs_review_path: str | None`, `review_list_error: str | None`.
  - `successful_languages[*]["status"]` is `"success"` or `"needs_review"`.
  - Batch file `needs_review.json` = `{"version": 1, "count": N, "items": [ReviewItem.to_dict(...)]}`, always written. `file` is `"<lang>/<output filename>"`, the same key the quality report uses.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_integrity_pipeline.py
import json
from pathlib import Path
from unittest.mock import patch

from srt_translator.core.config.models import LogMode, TranslationConfig
from srt_translator.core.final_check import verify_saved_file
from srt_translator.core.main import translate_srt_files
from srt_translator.core.translator.integrity import FileOutcome, ReviewItem

SRC = "1\n00:00:01,000 --> 00:00:02,000\nHello Acme\n\n2\n00:00:02,000 --> 00:00:03,000\nBye\n"


def _policies():
    return {
        "policy_defaults": {"target_batch_size": 5, "max_batch_size": 10, "allow_placeholder_apostrophe": True},
        "languages": {"es": {"name": "Spanish", "cps_cap": 20}},
    }


def _config(tmp_path, dnt=("Acme",)):
    src = tmp_path / "input.srt"
    src.write_text(SRC, encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    return TranslationConfig(
        target_languages={"Spanish": "es"},
        output_directory=out,
        api_key="sk-test",
        log_mode=LogMode.STANDARD,
        mode="GUI",
        language_policies=_policies(),
        files=(src,),
        dnt_terms=tuple(dnt),
    )


def _factory(text, items):
    def factory(**_kwargs):
        class Stub:
            def translate_file(self, *, input_filepath, output_filepath, target_lang, **_):
                Path(output_filepath).parent.mkdir(parents=True, exist_ok=True)
                Path(output_filepath).write_text(text, encoding="utf-8")
                return FileOutcome("needs_review" if items else "clean", list(items), text)

        return Stub()

    return factory


def test_verify_saved_file_detects_structure_and_changes(tmp_path):
    src = tmp_path / "s.srt"
    src.write_text(SRC, encoding="utf-8")
    saved = tmp_path / "t.srt"
    written = SRC.replace("Hello", "Hola")
    saved.write_text(written, encoding="utf-8")
    assert verify_saved_file(saved, src, written) == (True, [])
    saved.write_text(written.replace("Bye", "Adiós"), encoding="utf-8")
    ok, items = verify_saved_file(saved, src, written)
    assert ok and [(i.cue_id, i.reason) for i in items] == [(2, "changed_after_write")]
    saved.write_text(written.replace("00:00:03,000", "00:00:04,000"), encoding="utf-8")
    assert verify_saved_file(saved, src, written)[0] is False


def test_needs_review_list_written_and_language_not_failed(tmp_path):
    cfg = _config(tmp_path)
    item = ReviewItem(1, "name_moved_in", (2,), None, "Acme belongs to cue 2")
    with patch("srt_translator.core.main.SRTTranslator", side_effect=_factory(SRC, [item])):
        summary = translate_srt_files(cfg)
    assert summary["failed_languages"] == []
    assert summary["successful_languages"][0]["status"] == "needs_review"
    assert summary["needs_review_count"] == 1
    data = json.loads(Path(summary["needs_review_path"]).read_text(encoding="utf-8"))
    assert data["count"] == 1
    assert data["items"][0]["file"] == "es/input - ES.srt"
    assert data["items"][0]["reason"] == "name_moved_in"


def test_clean_run_writes_empty_list(tmp_path):
    with patch("srt_translator.core.main.SRTTranslator", side_effect=_factory(SRC, [])):
        summary = translate_srt_files(_config(tmp_path))
    assert summary["needs_review_count"] == 0
    assert json.loads(Path(summary["needs_review_path"]).read_text(encoding="utf-8"))["items"] == []


def test_fixer_change_after_write_is_flagged(tmp_path):
    leftover = SRC.replace("Hello Acme", "Hola __DNT_TERM_0__")
    with patch("srt_translator.core.main.SRTTranslator", side_effect=_factory(leftover, [])):
        summary = translate_srt_files(_config(tmp_path))
    data = json.loads(Path(summary["needs_review_path"]).read_text(encoding="utf-8"))
    assert {(i["cue_id"], i["reason"]) for i in data["items"]} == {(1, "changed_after_write")}
    assert summary["successful_languages"][0]["status"] == "needs_review"


def test_review_list_write_failure_is_reported(tmp_path):
    with patch("srt_translator.core.main.SRTTranslator", side_effect=_factory(SRC, [])), patch(
        "srt_translator.core.main._write_needs_review", side_effect=OSError("disk full")
    ):
        summary = translate_srt_files(_config(tmp_path))
    assert summary["review_list_error"] == "disk full"
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `venv/bin/python -m pytest tests/test_integrity_pipeline.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'srt_translator.core.final_check'`

- [ ] **Step 3: Create `final_check.py`**

```python
# srt_translator/core/final_check.py
"""Re-read a saved translation and compare it with its source and with what was written."""

from __future__ import annotations

from pathlib import Path

from srt_translator.core.translator.integrity import PH_RE, ReviewItem
from srt_translator.core.translator.translator import _load_and_parse_file, parse_srt


def verify_saved_file(saved: Path, source: Path, written_text: str) -> tuple[bool, list[ReviewItem]]:
    """Return (structure_ok, review_items).

    structure_ok is False when cue numbers or timings differ from the source.
    Review items flag cues whose text changed after the translator wrote the file,
    and any marker left in the output.
    """
    src = _load_and_parse_file(str(source))
    out = parse_srt(saved.read_text(encoding="utf-8"))
    if len(out) != len(src) or any((a.idx, a.start, a.end) != (b.idx, b.start, b.end) for a, b in zip(src, out)):
        return False, []
    written = {s.idx: s.text for s in parse_srt(written_text)}
    items: list[ReviewItem] = []
    for sub in out:
        if written.get(sub.idx) != sub.text:
            items.append(ReviewItem(sub.idx, "changed_after_write", (), None, "text changed after translation"))
        elif PH_RE.search(sub.text) or "__DNT" in sub.text:
            items.append(ReviewItem(sub.idx, "marker_left_in_output", (), None, "placeholder text in output"))
    return True, items
```

- [ ] **Step 4: Modify `core/main.py`**
  - **Imports.** Add `from srt_translator.core.final_check import verify_saved_file` and `from srt_translator.core.translator.integrity import FileOutcome`.
  - **Module-level helper:**

```python
def _write_needs_review(batch_dir: str, items: list[dict]) -> str:
    path = os.path.join(batch_dir, "needs_review.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "count": len(items), "items": items}, f, ensure_ascii=False, indent=2)
    return path
```

  - **Before the language loop:** `outcomes: list[tuple[str, str, str, str, FileOutcome]] = []` (lang_name, lang_code, source path, output path, outcome).
  - **In the file loop:** replace the `translator.translate_file(...)` call with:

```python
                    outcome = translator.translate_file(
                        input_filepath=file_path,
                        output_filepath=output_filepath,
                        target_lang=lang_code,
                        evidence_dir=os.path.join(batch_dir, "artifacts", "integrity", lang_code, file_base),
                    )
                    outcomes.append((lang_name, lang_code, file_path, output_filepath, outcome))
```

  - **In the success branch:** replace the `successful_languages.append(...)` line with:

```python
                lang_status = (
                    "needs_review"
                    if any(o.status == "needs_review" for (_n, c, _s, _p, o) in outcomes if c == lang_code)
                    else "success"
                )
                successful_languages.append({"language": lang_name, "code": lang_code, "status": lang_status})
```

  - **After the fixer block** (after :372), insert:

```python
        # Final check on the saved files (after any fixer activity)
        review_rows: list[dict] = []
        for lang_name, lang_code, src_path, out_path, outcome in outcomes:
            rel = f"{lang_code}/{os.path.basename(out_path)}"
            ok, extra = verify_saved_file(Path(out_path), Path(src_path), outcome.written_text)
            if not ok:
                logger.error("Saved file failed the structural check: %s", rel)
                successful_languages = [e for e in successful_languages if e["code"] != lang_code]
                if not any(e["code"] == lang_code for e in failed_languages):
                    failed_languages.append(
                        {"language": lang_name, "code": lang_code, "error_type": "IntegrityFailure",
                         "message": f"saved file structure differs from source: {rel}"}
                    )
                continue
            items = list(outcome.review_items) + extra
            if items:
                for entry in successful_languages:
                    if entry["code"] == lang_code:
                        entry["status"] = "needs_review"
            review_rows.extend(i.to_dict(file=rel, language=lang_code) for i in items)
        successful_translations = len(successful_languages)
        needs_review_path: str | None = None
        review_list_error: str | None = None
        try:
            needs_review_path = _write_needs_review(batch_dir, review_rows)
            logger.info("Cues needing review: %d (%s)", len(review_rows), needs_review_path)
        except OSError as e:
            review_list_error = str(e)
            logger.error("Failed to write needs_review.json: %s", e)
```

  - **Return dict:** add `"needs_review_count": len(review_rows), "needs_review_path": needs_review_path, "review_list_error": review_list_error,`. `errors` stays `total_operations - successful_translations`.

  `IntegrityFailure` is a `RuntimeError`, so the existing `except RuntimeError` branch records the language as failed with `error_type` `IntegrityFailure`, as it does for other per-language errors.

- [ ] **Step 5: Update the three test stubs.** Each `translate_file(*, input_filepath, output_filepath, target_lang)` stub becomes `translate_file(*, input_filepath, output_filepath, target_lang, **_)`. Instead of writing `"ok"`, it copies the input file (`Path(output_filepath).write_text(Path(input_filepath).read_text(encoding="utf-8"), encoding="utf-8")`) and returns `FileOutcome("clean", [], <that text>)`. Import `FileOutcome` from `srt_translator.core.translator.integrity`.

- [ ] **Step 6: Run the tests**

Run: `venv/bin/python -m pytest tests/test_integrity_pipeline.py tests/test_failed_languages_translation.py tests/test_translation_retry_status.py tests/test_api_key_audit.py tests/test_orchestrator.py tests/test_orchestrator_pipeline.py -v`
Expected: all PASS

- [ ] **Step 7: Commit**

```bash
git add srt_translator/core/final_check.py srt_translator/core/main.py tests/
git commit -m "feat(core): re-check saved files after the fixer and write needs_review.json"
```

---

### Task 7: Truthful status in API, CLI and GUI

**Files:**
- Modify: `srt_translator/api.py`, `srt_translator/cli/app.py` (:176–245), `srt_translator/gui/utils/validation.py` (`show_translation_results`), `srt_translator/gui/workers/translation_worker.py` (eval-failure message)
- Test: `tests/test_integrity_pipeline.py` (append); `tests/gui/test_translation_results_dialog.py` (create)

**Interfaces:**
- Consumes: summary keys from Task 6.
- Produces:
  - `Translator.run()["status"]` in `"success" | "partial" | "failed" | "cancelled"`, plus `"needs_review_count"` and `"needs_review_path"`.
  - CLI exit codes: 0 clean, 1 any failure, 2 completed with cues needing review.
  - `summary_message(results) -> str` in `gui/utils/validation.py`, testable without Qt.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_integrity_pipeline.py (append)
from srt_translator.api import overall_status


def test_overall_status():
    base = {"successes": 1, "errors": 0, "needs_review_count": 0, "cancelled": False, "review_list_error": None}
    assert overall_status(base) == "success"
    assert overall_status({**base, "needs_review_count": 3}) == "partial"
    assert overall_status({**base, "errors": 1}) == "partial"
    assert overall_status({**base, "successes": 0, "errors": 1}) == "failed"
    assert overall_status({**base, "review_list_error": "disk full"}) == "failed"
    assert overall_status({**base, "cancelled": True}) == "cancelled"
```

```python
# tests/gui/test_translation_results_dialog.py
from srt_translator.gui.utils.validation import summary_message


def test_summary_message_mentions_cues_needing_review():
    results = {
        "successful_languages": [{"code": "zh-Hans", "status": "needs_review"}],
        "failed_languages": [],
        "needs_review_count": 8,
        "output_directory": "out",
    }
    title, body = summary_message(results)
    assert title == "Translation Complete — Review Needed"
    assert "Translation completed; 8 cues need review" in body
    assert "needs_review.json" in body


def test_summary_message_clean_run():
    results = {"successful_languages": [{"code": "es", "status": "success"}], "failed_languages": [],
               "needs_review_count": 0, "output_directory": "out"}
    title, body = summary_message(results)
    assert title == "Translation Complete"
    assert "need review" not in body
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `venv/bin/python -m pytest tests/test_integrity_pipeline.py::test_overall_status tests/gui/test_translation_results_dialog.py -v`
Expected: FAIL with `ImportError: cannot import name 'overall_status'` and `'summary_message'`

- [ ] **Step 3: Implement `api.py`**

```python
def overall_status(summary: dict[str, Any]) -> str:
    if summary.get("cancelled"):
        return "cancelled"
    if summary.get("review_list_error") or (summary.get("errors", 0) and not summary.get("successes", 0)):
        return "failed"
    if summary.get("errors", 0) or summary.get("needs_review_count", 0):
        return "partial"
    return "success"


_MESSAGES = {
    "success": "Translation completed successfully",
    "partial": "Translation completed with items that need attention",
    "failed": "Translation failed",
    "cancelled": "Translation cancelled",
}
```

In `Translator.run()`, compute `status = overall_status(summary)`. Return `"status": status` and `"message": _MESSAGES[status]` in place of the fixed strings, and add `"needs_review_count": summary.get("needs_review_count", 0)` and `"needs_review_path": summary.get("needs_review_path")`.

- [ ] **Step 4: Implement the CLI.** In `cli/app.py`:
  - Replace `logger.info("Translation completed successfully")` (:180) with:

```python
        status = results.get("status", "success")
        nr = results.get("needs_review_count", 0)
        if status == "failed" or results.get("failed", 0):
            logger.error("Translation finished with failures (status=%s)", status)
            exit_code = 1
        elif nr:
            logger.warning("Translation completed; %s cues need review: %s", nr, results.get("needs_review_path"))
            exit_code = 2
        else:
            logger.info("Translation completed successfully")
            exit_code = 0
```

  - Change the final `return 0` (:245) to `return exit_code`, and initialise `exit_code = 0` before the `try:` that contains the translation.

- [ ] **Step 5: Implement the GUI.**
  - In `gui/utils/validation.py`, extract the title and body logic of `show_translation_results` into `summary_message(results) -> tuple[str, str]` and call it from `show_translation_results`.
  - In the no-failure case, when `results.get("needs_review_count", 0) > 0`, set the title to `"Translation Complete — Review Needed"` and use the Warning icon. Start the body with `f"Translation completed; {n} cues need review. See needs_review.json in the batch folder.\n\n"`.
  - In the failure case, append the same sentence when `n > 0`.
  - In `gui/workers/translation_worker.py`, replace the message `f"Evaluation failed: {e} (translation completed successfully)"` with `f"Evaluation failed: {e} (translation status: {results.get('status', 'unknown')})"`.

- [ ] **Step 6: Run the tests**

Run: `venv/bin/python -m pytest tests/test_integrity_pipeline.py tests/gui -v`
Expected: all PASS

- [ ] **Step 7: Commit**

```bash
git add srt_translator/api.py srt_translator/cli/app.py srt_translator/gui tests/
git commit -m "fix(status): report partial and needs-review outcomes truthfully in API, CLI and GUI"
```

---

### Task 8: The quality report never says "ready to use" while cues need review

**Files:**
- Modify: `srt_translator/report/compiler.py` (`compile_report`, after the decision block :112–121)
- Modify: `srt_translator/presenters/eval_md/build.py` (:136–141), `srt_translator/presenters/eval_html/build.py` (:219–224)
- Test: `tests/test_report_compiler.py` (append)

**Interfaces:**
- Consumes: `<batch_dir>/needs_review.json` (Task 6). The compiler's `artifacts_dir` is `<batch_dir>/artifacts`.
- Produces: `report["needs_review"] = {"count": int, "path": str | None}`. When count > 0, the decision is never `"pass"`, and listed files are never `"ready"`.

- [ ] **Step 1: Write the failing test** (append to `tests/test_report_compiler.py`; reuse that file's existing helper that writes a minimal `eval_report.json` and `ai_config.json` into a temp `artifacts` folder. If it has none, write them inline in the shape its other tests use.)

```python
def test_needs_review_list_blocks_ready_verdict(tmp_path):
    artifacts = tmp_path / "artifacts"
    _write_minimal_clean_inputs(artifacts)  # the file's existing clean-eval helper
    (tmp_path / "needs_review.json").write_text(
        json.dumps({"version": 1, "count": 2, "items": [
            {"file": "es/a - ES.srt", "language": "es", "cue_id": 3, "reason": "name_missing",
             "neighbours": [], "evidence": None, "detail": ""},
            {"file": "es/a - ES.srt", "language": "es", "cue_id": 4, "reason": "empty_after_retries",
             "neighbours": [], "evidence": None, "detail": ""},
        ]}),
        encoding="utf-8",
    )
    report = json.loads(compile_report(artifacts).read_text(encoding="utf-8"))
    assert report["decision"] == "review"
    assert "2 cues need review" in report["one_liner"]
    assert "ready to use" not in report["one_liner"]
    assert report["needs_review"] == {"count": 2, "path": "needs_review.json"}
    for files in report["file_status"].values():
        if "es/a - ES.srt" in files:
            assert files["es/a - ES.srt"] == "review"
```

- [ ] **Step 2: Run the test to verify it fails**

Run: `venv/bin/python -m pytest tests/test_report_compiler.py::test_needs_review_list_blocks_ready_verdict -v`
Expected: FAIL (`KeyError: 'needs_review'`, or decision `"pass"`)

- [ ] **Step 3: Implement.** In `compile_report`, after `file_status = _compute_file_status(eval_data)`:

```python
    needs_review = _load_needs_review(artifacts_dir.parent)
    if needs_review["count"]:
        flagged = {item.get("file") for item in needs_review["items"]}
        for files in file_status.values():
            for name in files:
                if name in flagged and files[name] == "ready":
                    files[name] = "review"
        note = f"Translation completed; {needs_review['count']} cues need review. See needs_review.json."
        if decision_level == "pass":
            decision_level = "review"
            one_liner = note
        else:
            one_liner = f"{one_liner} {note}"
```

Add `"needs_review": {"count": needs_review["count"], "path": needs_review["path"]}` to the `report` dict, and add the helper:

```python
def _load_needs_review(batch_dir: Path) -> dict[str, Any]:
    path = batch_dir / "needs_review.json"
    if not path.exists():
        return {"count": 0, "path": None, "items": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    items = data.get("items", [])
    return {"count": len(items), "path": "needs_review.json", "items": items}
```

In both presenters, change the "No Issues Found" else branch: when `data.get("needs_review", {}).get("count")` is non-zero, render `⚠️ Translation completed; N cues need review. See needs_review.json.` instead of "Everything looks great! Your translated files are ready to use."

- [ ] **Step 4: Run the tests**

Run: `venv/bin/python -m pytest tests/test_report_compiler.py tests/test_presenters.py tests/test_presenters_parity_v2.py tests/test_emit_all_reports.py -v`
Expected: all PASS

- [ ] **Step 5: Commit**

```bash
git add srt_translator/report srt_translator/presenters tests/test_report_compiler.py
git commit -m "fix(report): never declare files ready while cues need review"
```

---

### Task 9: Full verification and pull request

- [ ] **Step 1: Run every check**

```bash
venv/bin/python -m pytest -q
venv/bin/python -m pre_commit run --all-files
```
Expected: all tests pass. Pre-commit is clean except the known `tests/test_translation_retry_status.py` format notice that `main` already has; do not reformat unrelated files.

- [ ] **Step 2: Confirm public-repo hygiene.** Check the branch diff for course material and secrets:

```bash
git diff main --stat
git diff main | grep -n -i -E "yan|natalie|input metrics|working-backwards-localization|sk-[a-z0-9]{10}" || echo "clean"
```
Expected: `clean`. Synthetic examples only.

- [ ] **Step 3: Push and open the PR** for the external reviewer. The body lists:
  - the behaviour changes (no deletion; needs_review; statuses; exit codes 0/1/2; empty glossary omitted);
  - the deferred items from Global Constraints;
  - that `error_policy` no longer changes marker handling (STRICT now fails on review items);
  - that drift not involving a protected term is **not** detected by this PR.

```bash
git push -u origin fix/integrity-no-silent-loss
gh pr create --title "Integrity: no silent loss of protected terms; needs-review outcome" --body-file /tmp/pr-body.md
```
