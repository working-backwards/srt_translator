# srt_translator/core/translator/translator.py
from __future__ import annotations

import functools
import logging
import math
import os
import random
import re
import time
from collections import Counter, deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from re import Pattern
from typing import (
    Any,
    TypeAlias,
    cast,
)

from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    NotFoundError,
    OpenAI,
    PermissionDeniedError,
    RateLimitError,
)

# OpenAI client
from openai.types.chat import (
    ChatCompletionAssistantMessageParam,
    ChatCompletionDeveloperMessageParam,
    ChatCompletionSystemMessageParam,
    ChatCompletionToolMessageParam,
    ChatCompletionUserMessageParam,
)

from srt_translator.config.model_config_loader import build_call_params
from srt_translator.core.config.language_config import LanguageConfig
from srt_translator.core.constants import (
    DEFAULT_TEMPERATURE,
    DIAG_MAX_PROBE_BATCH_IDS,
    DIAG_MAX_SOURCE_ITEMS,
    DIAG_RESPONSE_PREVIEW_CHARS,
    MAX_BATCH_SIZE,
    MAX_COMPLETION_TOKENS_DIAGNOSTIC,
    MAX_COMPLETION_TOKENS_FALLBACK,
    MAX_COMPLETION_TOKENS_TRANSLATION_BATCH,
    MAX_CONSECUTIVE_DECODE_FAILURES,
    MAX_JSON_RETRIES_PER_SEGMENT,
    MAX_SPLIT_DEPTH,
    MAX_TRANSLATION_TOKEN_RATIO,
    MICRO_BACKOFF_BASE,
    MICRO_BACKOFF_CAP,
    MIN_TRANSLATION_TOKEN_RATIO,
    OVERSIZE_RESPONSE_MULTIPLIER,
    STRICT_RETRY_FREQUENCY_PENALTY,
    STRICT_RETRY_TOKEN_CAP,
    STRICT_RETRY_TOKEN_FLOOR,
    STRICT_RETRY_TOKEN_MULTIPLIER,
    TRANSLATION_CONNECTION_RETRY_BASE_S,
    TRANSLATION_CONNECTION_RETRY_CAP_S,
    TRANSLATION_MAX_CONNECTION_RETRIES,
)
from srt_translator.core.retry import compute_retry_delay, is_quota_error, parse_retry_after
from srt_translator.core.translator.diagnostics import (
    MalformedProbeBudget,
    estimate_tokens,
    looks_like_repetitive_loop,
    probe_malformed_json_with_translator,
    snip,
)
from srt_translator.core.translator.evidence import EvidenceRecorder
from srt_translator.core.translator.integrity import (
    MAX_INTEGRITY_RECOVERY_REQUESTS,
    FileOutcome,
    IntegrityFailure,
    MarkerFinding,
    ReplyError,
    ReviewItem,
    batch_score,
    check_markers,
    content_problem,
    describe_findings,
    marker_counts,
    normalize_markers,
    parse_reply,
    preprocessing_conflicts,
    remove_unsupported,
    restore_supported,
)
from srt_translator.core.translator.subtitle_formatter import format_subtitle_text
from srt_translator.core.translator.term_handler import TermHandler, ensure_flat_termbase
from srt_translator.core.utils.log_types import LoggerLike
from srt_translator.prompts.diagnostics import build_oversize_diagnostic_system_prompt, build_oversize_probe_question
from srt_translator.prompts.translation import (
    build_single_string_fallback_prompt,
    build_translation_prompt,
)

# Token caps: use MAX_COMPLETION_TOKENS_TRANSLATION_BATCH (4096) for any call that returns
# JSON with multiple subtitles (main batch and integrity recovery). Using a small cap (e.g. 120)
# truncates the response and produces empty subtitles. Use the smaller constants
# (DIAGNOSTIC, FALLBACK) or strict-retry computed cap only for single-answer or retry paths.

# ---------------------------
# Data models
# ---------------------------


@dataclass
class Subtitle:
    idx: int
    start: str  # "HH:MM:SS,mmm"
    end: str  # "HH:MM:SS,mmm"
    text: str


# ---------------------------
# Utilities
# ---------------------------


TIME_RE: Pattern[str] = re.compile(r"(?P<h>\d{2}):(?P<m>\d{2}):(?P<s>\d{2}),(?P<ms>\d{3})")

PH_RE: Pattern[str] = re.compile(r"__DNT_TERM_(\d+)__")

# Union type for OpenAI chat message params (for mypy)
ChatMsg: TypeAlias = (
    ChatCompletionDeveloperMessageParam
    | ChatCompletionSystemMessageParam
    | ChatCompletionUserMessageParam
    | ChatCompletionAssistantMessageParam
    | ChatCompletionToolMessageParam
)


def _parse_time_to_seconds(ts: str) -> float:
    m = TIME_RE.match(ts)
    if not m:
        return 0.0
    h = int(m.group("h"))
    m_ = int(m.group("m"))
    s = int(m.group("s"))
    ms = int(m.group("ms"))
    return h * 3600 + m_ * 60 + s + ms / 1000.0


def parse_srt(text: str) -> list[Subtitle]:
    """
    Parse SRT content into Subtitle objects.
    Handles empty cues correctly by stopping at blank lines or next index.
    """
    subs: list[Subtitle] = []

    # Split into blocks by double newlines
    blocks = re.split(r"\r?\n\r?\n", text.strip())

    for block in blocks:
        if not block.strip():
            continue

        lines = block.strip().split("\n")
        if len(lines) < 2:
            continue

        try:
            # First line should be index
            idx = int(lines[0].strip())

            # Second line should be timing
            timing_match = re.match(r"(\d{2}:\d{2}:\d{2},\d{3})\s*-->\s*(\d{2}:\d{2}:\d{2},\d{3})", lines[1])
            if not timing_match:
                continue

            start, end = timing_match.groups()

            # Remaining lines are text (may be empty)
            body = "\n".join(lines[2:]).strip() if len(lines) > 2 else ""

            subs.append(Subtitle(idx=idx, start=start, end=end, text=body))

        except (ValueError, IndexError) as exc:
            # Skip malformed blocks; log once per block for visibility at debug level.
            # This preserves resiliency without hiding systematic formatting issues.
            logging.getLogger(__name__).debug("Skipping malformed SRT block: %s", exc)
            continue

    return subs


def render_srt(subs: Sequence[Subtitle]) -> str:
    """
    Render target SRT using original timings.
    IMPORTANT: We ALWAYS emit a block—even if the translated text is empty.
    This preserves 1:1 cue parity and timings, allowing the evaluator to
    surface true 'Missing translation' instead of silently shifting indices.
    """
    parts: list[str] = []
    for i, sub in enumerate(subs, start=1):
        translated = (sub.text or "").strip()
        parts.append(str(i))
        parts.append(f"{sub.start} --> {sub.end}")
        parts.append(translated if translated else "")
        parts.append("")  # blank line
    return "\n".join(parts).rstrip() + "\n"


def _is_english_code(code: str | None) -> bool:
    """True for "en" and regional variants such as "en-US" (case-insensitive)."""
    return (code or "").strip().lower().split("-")[0] == "en"


@functools.lru_cache(maxsize=1024)
def _glossary_pattern(term: str, english_suffixes: bool) -> Pattern[str]:
    """Relevance pattern for one termbase source term (prompt glossary only).

    Case-insensitive; the term's words may be separated by any whitespace; the match must
    start and end at a word boundary. With ``english_suffixes`` (English sources only), an
    optional plural ending "s" or "es" may follow: "processes" matches "process",
    "processor" does not. Otherwise only the exact phrase matches, because the app does
    not assume an English source. Possessives never get here: find-and-replace already
    matches the singular before an apostrophe. Irregular plurals and hyphen variants are
    not handled.
    """
    words = [re.escape(w) for w in term.split()]
    suffix = r"(?:s|es)?" if english_suffixes else ""
    return re.compile(r"(?<!\w)" + r"\s+".join(words) + suffix + r"(?!\w)", re.IGNORECASE)


def build_termbase_block(
    termbase: Mapping[str, str],
    src_items: Sequence[str],
    *,
    english_source: bool = False,
) -> str:
    """Render the prompt's TERMINOLOGY glossary for one batch.

    Args:
        termbase: One language's flat ``{source_term: target_term}`` mapping.
        src_items: The batch's source texts AFTER termbase substitution and DNT
            placeholders. A term the find-and-replace already handled is no longer
            present and is not repeated.
        english_source: True only when the detected source language is English;
            enables the plural endings "s"/"es". Unknown or mixed sources: False.

    An entry is listed when its source term still appears in at least one item, checked
    item by item (never across items, because the prompt treats each item as an
    independent subtitle). Entries that differ only in capitalisation and share a target
    are listed once. Returns "(none)" when nothing is relevant.
    """
    lines: list[str] = []
    seen: set[tuple[str, str]] = set()
    for source, target in termbase.items():
        term = source.strip()
        if not term:
            continue
        key = (term.casefold(), target.strip())
        if key in seen:
            continue
        pattern = _glossary_pattern(term, english_source)
        if any(pattern.search(item or "") for item in src_items):
            seen.add(key)
            lines.append(f"- {source} → {target}")
    return "\n".join(lines) if lines else "(none)"


def _is_invalid_translation(text: str, src: str | None = None) -> bool:
    if not text:
        return True
    t = text.strip()
    if not t:
        return True
    if re.fullmatch(r"[\W\d_]+", t):
        # Punctuation/digit-only output is usually a model failure (collapsed
        # placeholder, dropped content). Exception: when the source itself is
        # punctuation/digit-only (isolated year, dollar amount, ellipsis,
        # chapter marker), returning it unchanged IS the correct translation.
        # Strict identity match — partial matches still count as failures.
        if src is not None and t == src.strip():
            return False
        return True
    return False


# ---------------------------
# Stage 1A Helper Methods (stay in translator.py)
# ---------------------------


def _load_and_parse_file(input_filepath: str) -> list[Subtitle]:
    """Load and parse SRT file into subtitle objects."""
    for encoding in ("utf-8", "utf-16", "iso-8859-1"):
        try:
            with open(input_filepath, encoding=encoding) as f:
                src_text = f.read()
            break
        except (UnicodeDecodeError, UnicodeError):
            continue
    else:
        raise UnicodeDecodeError(
            "multi",
            b"",
            0,
            1,
            f"Failed to decode {input_filepath} with utf-8, utf-16, or iso-8859-1",
        )
    src_subs = parse_srt(src_text)
    if not src_subs:
        raise ValueError("Empty or invalid SRT: no subtitle blocks found.")
    return src_subs


def _format_and_append_subtitles(
    batch: list[Subtitle],
    tgt_texts: list[str],
    target_lang: str,
    cps_cap: int | None,
) -> list[Subtitle]:
    """Format subtitles with CPS and append to global list."""
    formatted_subs = []
    for s, tgt in zip(batch, tgt_texts, strict=True):
        start_s = _parse_time_to_seconds(s.start)
        end_s = _parse_time_to_seconds(s.end)
        formatted = format_subtitle_text(
            lang_code=target_lang.lower(),
            text=tgt,
            start_ms=int(start_s * 1000),  # Convert seconds to milliseconds
            end_ms=int(end_s * 1000),  # Convert seconds to milliseconds
            cps_cap=cps_cap or 20,  # Default to 20 if None
        )
        formatted_subs.append(Subtitle(idx=s.idx, start=s.start, end=s.end, text=formatted))
    return formatted_subs


# ---------------------------
# SRTTranslator
# ---------------------------


class TranslationCancelledError(Exception):
    """Raised when translation is cancelled by user."""


class SRTTranslator:
    # Explicit attribute types to avoid "Cannot determine type of X"
    logger: LoggerLike
    term_handler: TermHandler

    # Expert configuration - modify these values as needed
    MAX_BATCH_SIZE = MAX_BATCH_SIZE  # Maximum subtitles per batch (safety cap)
    # Internal bounded shape-lock caps (not user-configurable)
    _MAX_SPLIT_DEPTH = MAX_SPLIT_DEPTH
    _MAX_JSON_RETRIES_PER_SEGMENT = MAX_JSON_RETRIES_PER_SEGMENT
    _MAX_CONSECUTIVE_DECODE_FAILURES = MAX_CONSECUTIVE_DECODE_FAILURES
    _MICRO_BACKOFF_BASE_S = MICRO_BACKOFF_BASE
    _MICRO_BACKOFF_CAP_S = MICRO_BACKOFF_CAP

    def __init__(
        self,
        *,
        dnt_terms: list[str],
        termbase: Mapping[str, str],
        api_key: str,
        logger: logging.Logger,  # Required - no fallback allowed
        translation_model_name: str,
        batch_size: int,
        error_policy: str = "STRICT",
        temperature: float | None = None,
        language_config: LanguageConfig,
        tone: str = "neutral",
        source_lang: str | None = None,
        retry_status_callback: Callable[[str], None] | None = None,
        stop_check: Callable[[], bool] | None = None,
    ) -> None:
        if logger is None:
            raise ValueError("SRTTranslator requires an application logger (non-None).")

        self.dnt_terms = dnt_terms or []
        # One language's flat termbase {source_term: target_term}; rejects the nested config shape.
        self.termbase: dict[str, str] = ensure_flat_termbase(termbase)
        self.translation_model_name = translation_model_name
        self.batch_size = min(MAX_BATCH_SIZE, max(1, int(batch_size)))
        self.error_policy = error_policy.upper()
        self.tone = tone.lower() if tone else "neutral"
        self.source_lang = source_lang
        self.temperature = max(0.0, min(2.0, temperature if temperature is not None else DEFAULT_TEMPERATURE))

        # Log the tone setting for debugging
        if isinstance(logger, logging.LoggerAdapter):
            logger.logger.debug("SRTTranslator initialized with tone: '%s'", self.tone)
        else:
            logger.debug("SRTTranslator initialized with tone: '%s'", self.tone)

        # Make a namespaced child for clarity in logs
        if isinstance(logger, logging.LoggerAdapter):
            self.logger = logger.logger.getChild("core.translator")
        else:
            self.logger = logger.getChild("core.translator")

        # If caller gave an adapter, re-wrap child with the same extra
        if isinstance(logger, logging.LoggerAdapter):
            self.logger = logging.LoggerAdapter(self.logger, logger.extra)

        if language_config is None:
            raise ValueError("SRTTranslator requires a LanguageConfig (non-None).")
        self.language_config = language_config

        # Initialize TermHandler for DNT and termbase management
        self.term_handler = TermHandler(
            dnt_terms=self.dnt_terms,
            termbase=self.termbase,
            lang_code=None,  # Will be set per file/lang
            logger=self.logger,
        )

        if OpenAI is None:
            raise RuntimeError("OpenAI client not available; install/openai and configure API key.")

        self.client = OpenAI(api_key=api_key, timeout=120.0)

        # One-shot advisory probe budget per (file, lang)
        self._probe_budget = MalformedProbeBudget()
        # Probe budget: only ask the "why was it oversized?" question once per target language
        self._probe_budget_langs: set[str] = set()
        # Simple per-file/lang circuit breaker for repeated JSON failures
        self._consecutive_decode_failures = 0
        self._model_invalid = False
        self.retry_status_callback = retry_status_callback
        self.stop_check = stop_check
        self._evidence: EvidenceRecorder | None = None

    def _strict_retry_kwargs(self, src_items: list[str]) -> dict[str, Any]:
        """
        Strict decoding for retries: cools repetition and caps length conservatively,
        but guarantees enough budget to close the JSON wrapper even for tiny inputs.
        Uses a computed cap (STRICT_RETRY_*), not the generic 120-token constant, so
        retries get enough tokens for valid JSON without allowing runaway length.
        """
        src_tok = sum(estimate_tokens(s or "") for s in src_items)
        cap = int(math.ceil(STRICT_RETRY_TOKEN_MULTIPLIER * max(1, src_tok)))
        floor = STRICT_RETRY_TOKEN_FLOOR  # <-- token floor: prevents cut-off JSON on very short cues
        max_completion_tokens = min(STRICT_RETRY_TOKEN_CAP, max(floor, cap))
        base = build_call_params(
            self.translation_model_name,
            max_completion_tokens=max_completion_tokens,
            temperature=self.temperature,
            frequency_penalty=STRICT_RETRY_FREQUENCY_PENALTY,
            presence_penalty=0.0,
        )
        # Optional: stop right after JSON; remove if provider doesn't support 'stop'
        base["stop"] = ["]}"]
        return base

    def _emit_retry_status(self, message: str) -> None:
        """Emit retry status to GUI if callback exists."""
        try:
            if self.retry_status_callback:
                self.retry_status_callback(message)
        except Exception as exc:
            self.logger.debug("retry_status_callback raised: %s", exc)

    def _setup_file_logging(
        self: SRTTranslator, input_filepath: str, target_lang: str
    ) -> logging.LoggerAdapter[logging.Logger]:
        """Setup file-scoped logging with file/lang context."""

        # Ensure we pass a real `logging.Logger` to LoggerAdapter (not a LoggerAdapter / Protocol)
        if isinstance(self.logger, logging.LoggerAdapter):
            base_logger: logging.Logger = self.logger.logger
        else:
            base_logger = cast(logging.Logger, self.logger)

        extra: Mapping[str, object] = {
            "run_id": getattr(self.logger, "extra", {}).get("run_id", "n/a"),
            "file": os.path.basename(input_filepath),
            "lang": target_lang,
        }

        # Parameterize the adapter so MyPy knows its type argument
        file_logger: logging.LoggerAdapter[logging.Logger] = logging.LoggerAdapter(base_logger, extra)
        return file_logger

    # --- Sentence-aware batching ----------------------------
    def _source_sentence_endings(self) -> tuple[str, ...]:
        """Sentence-ending punctuation for the SOURCE language, used to pick
        batch boundaries.

        Batching groups SOURCE cues, so terminators must come from the source
        language, not the target. (Previously this looked up the TARGET
        language's endings and applied them to source text; CJK targets never
        matched English source, so every batch was force-cut at max_size.)

        Uses get_sentence_endings(), which defaults to a generic Latin set when
        a language declares none -- unlike get_language_rules(), whose empty
        list used to overwrite the default and disable breaks entirely. Falls
        back to that generic set when the source is unknown or mixed.
        """
        default = (".", "!", "?", "…")
        try:
            src = getattr(self, "source_lang", None)
            if self.language_config and src:
                endings = self.language_config.get_sentence_endings(src)
                # Non-empty only: an empty list must not clobber the default.
                if endings:
                    return tuple(endings)
        except (AttributeError, TypeError, KeyError) as exc:
            self.logger.debug(
                "No source sentence_endings for %s (%s: %s)",
                getattr(self, "source_lang", None),
                type(exc).__name__,
                exc,
            )
        return default

    def _create_batches(
        self,
        subtitles: list[Subtitle],
        target_size: int,
        max_size: int,
    ) -> list[list[Subtitle]]:
        """
        Group consecutive subtitles into batches that prefer ending at a natural
        sentence boundary once the target size is reached, without exceeding
        the maximum size.  Each subtitle remains its own item (1:1 id mapping).
        """
        if not subtitles:
            return []

        batches: list[list[Subtitle]] = []
        current: list[Subtitle] = []

        # Sentence endings are a SOURCE-side decision (we batch source cues).
        sentence_endings = self._source_sentence_endings()

        for sub in subtitles:
            current.append(sub)

            # If we hit the maximum cap, cut the batch immediately.
            if len(current) >= max_size:
                batches.append(current)
                current = []
                continue

            # If we've reached the target size, prefer to break on a sentence end.
            if len(current) >= target_size:
                text = (sub.text or "").strip()
                if text.endswith(sentence_endings):  # str.endswith accepts a tuple
                    batches.append(current)
                    current = []

        if current:
            batches.append(current)

        return batches

    # ---------- Stage 1A Helper Methods ----------

    def _create_batches_with_logging(
        self,
        src_subs: list[Subtitle],
        target_lang: str,
        file_logger: LoggerLike,
    ) -> list[list[Subtitle]]:
        """Create sentence-aware batches with logging setup."""
        batches = self._create_batches(
            subtitles=src_subs,
            target_size=int(self.batch_size),
            max_size=self.MAX_BATCH_SIZE,
        )

        # Report whether sentence-aware breaks actually fired (vs. forced max_size cuts).
        endings = self._source_sentence_endings()
        forced = sum(
            1 for b in batches if len(b) >= self.MAX_BATCH_SIZE and not (b[-1].text or "").strip().endswith(endings)
        )
        natural = len(batches) - forced
        file_logger.info(
            "Sentence-aware batching %s → %s: %d subs → %d batches "
            "(%d natural, %d forced; src_lang=%s, target=%d, max=%d)",
            os.path.basename(getattr(file_logger, "extra", {}).get("file", "unknown")),
            target_lang,
            len(src_subs),
            len(batches),
            natural,
            forced,
            getattr(self, "source_lang", None),
            self.batch_size,
            self.MAX_BATCH_SIZE,
        )
        return batches

    def _translate_batch_and_extract(
        self,
        src_items: list[str],
        batch_ids: list[int],
        target_lang: str,
        batch_logger: LoggerLike,
    ) -> list[str]:
        """Translate batch and extract target texts."""
        try:
            items = self._translate_with_simple_shape_lock(
                src_items,
                target_lang,
                self.termbase,
                batch_ids,
                logger=batch_logger,
            )
        except Exception:
            if self.logger.isEnabledFor(logging.DEBUG):
                self.logger.debug(
                    "Main batch translation failure - Payload sent (lang=%s, items=%d).",
                    target_lang,
                    len(src_items),
                )
            raise
        tgt_texts = [it.get("tgt", "") for it in items]
        return tgt_texts

    # ---------- Public API ----------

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
                        ReviewItem(
                            sub.idx,
                            "preprocessing_conflict",
                            neighbours(sub.idx),
                            None,
                            f"termbase replaced protected term(s): {names}",
                        )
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
            supported = set(sum((marker_counts(s) for s in src_items), Counter()))
            restored = [remove_unsupported(restore_supported(t, supported, index_to_term), supported) for t in best]
            # Empty-cue flags use the final texts, so a cue emptied by removing an invented marker is flagged.
            review.extend(self._review_items(batch, src_items, restored, findings, evidence, index_to_term, neighbours))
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
            {
                "attempt": 0,
                "ids": batch_ids,
                "source_items": src_items,
                "targets": best,
                "findings": [asdict(f) for f in best_findings],
                "score": list(best_score),
            },
        )
        for attempt in range(1, MAX_INTEGRITY_RECOVERY_REQUESTS + 1):
            if self.stop_check is not None and self.stop_check():
                raise TranslationCancelledError("Translation cancelled by user")
            empty_positions = [
                i for i, (s, t) in enumerate(zip(src_items, best, strict=True)) if s.strip() and not t.strip()
            ]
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
            except (APIConnectionError, APITimeoutError, APIStatusError) as ex:
                if isinstance(ex, RateLimitError) and is_quota_error(ex):
                    raise  # quota/billing exhausted: not transient
                if isinstance(ex, APIStatusError) and not isinstance(ex, RateLimitError) and ex.status_code < 500:
                    raise  # client errors (auth, bad request, ...) are not transient
                logger.warning(
                    "Recovery request %d for batch %s failed (%s); keeping best attempt",
                    attempt,
                    batch_ids,
                    type(ex).__name__,
                )
                continue  # counts as an attempt; the best attempt so far is kept
            candidate = [it["tgt"] for it in items]
            cand_findings = check_markers(src_items, candidate)
            cand_score = batch_score(src_items, candidate, cand_findings)
            self._record_evidence(
                "recovery-attempt",
                {
                    "attempt": attempt,
                    "ids": batch_ids,
                    "targets": candidate,
                    "findings": [asdict(f) for f in cand_findings],
                    "score": list(cand_score),
                },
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
                items.append(
                    ReviewItem(dst_id, "name_moved_in", (src_id,), evidence, f"{term} belongs to cue {src_id}")
                )
            elif f.kind == "missing" and f.expected_at is not None:
                cue = ids[f.expected_at]
                items.append(ReviewItem(cue, "name_missing", neighbours(cue), evidence, f"{term} is missing"))
            elif f.kind == "extra" and f.found_at is not None:
                cue = ids[f.found_at]
                items.append(ReviewItem(cue, "name_extra", neighbours(cue), evidence, f"extra {term}"))
            elif f.found_at is not None:
                cue = ids[f.found_at]
                items.append(
                    ReviewItem(
                        cue,
                        "unknown_marker",
                        neighbours(cue),
                        evidence,
                        f"__DNT_TERM_{f.marker}__ is not in the source; removed",
                    )
                )
        for sub, src, tgt in zip(batch, src_items, tgt_texts, strict=True):
            if src.strip() and not tgt.strip():
                items.append(ReviewItem(sub.idx, "empty_after_retries", neighbours(sub.idx), evidence, ""))
        return items

    # ---------- Core calls ----------

    def _translate_batch_json(
        self,
        *,
        src_items: list[str],
        target_lang: str,
        termbase: Mapping[str, str],
        batch_ids: list[int],
        strict: bool = False,
        recovery_note: str = "",
    ) -> list[dict[str, Any]]:
        """
        Ask for JSON ONLY: {"items":[{"id":<int>,"tgt":"..."}]}
        One item per input, same order and ids.
        """
        # self.source_lang is the detected source code ("en", "fr", ...) or None when unknown/mixed.
        termbase_block = build_termbase_block(termbase, src_items, english_source=_is_english_code(self.source_lang))
        if termbase_block != "(none)":
            self.logger.debug(
                "Glossary entries for batch (lang=%s, ids=%s): %d",
                target_lang,
                batch_ids,
                termbase_block.count("\n") + 1,
            )

        lang_hint = self.language_config.get_tone_hint(target_lang, self.tone)
        if lang_hint:
            self.logger.debug("Tone hint found for %s (%s): %s", target_lang, self.tone, lang_hint)
        else:
            self.logger.debug("No tone hint found for %s (%s)", target_lang, self.tone)

        system_prompt, user_prompt = build_translation_prompt(
            target_lang=target_lang,
            tone=self.tone,
            tone_hint=lang_hint,
            termbase_block=termbase_block,
            rendered_items=self._render_items_for_prompt(batch_ids, src_items),
            item_count=len(src_items),
            strict=strict,
            is_chinese=target_lang.lower().startswith("zh"),
            recovery_note=recovery_note,
        )

        # Prepare the messages payload for logging (typed for mypy)
        messages_payload: list[dict[str, str]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        messages_typed = cast(Sequence[ChatMsg], messages_payload)

        # Use JSON mode if available; otherwise rely on instruction.
        if strict:
            kwargs = self._strict_retry_kwargs(src_items)
        else:
            # Main batch path: response is JSON for up to MAX_BATCH_SIZE subtitles. A small
            # token cap (e.g. 120) truncates the JSON and yields empty subtitles; use
            # MAX_COMPLETION_TOKENS_TRANSLATION_BATCH.
            kwargs = {
                "response_format": {"type": "json_object"},
                **build_call_params(
                    self.translation_model_name,
                    max_completion_tokens=MAX_COMPLETION_TOKENS_TRANSLATION_BATCH,
                    temperature=self.temperature,
                ),
            }
        resp = self.client.chat.completions.create(
            model=self.translation_model_name,
            messages=messages_typed,
            **kwargs,
        )
        content = (resp.choices[0].message.content or "").strip()

        # --- Oversize/repetition diagnostics (purely advisory; never changes flow) ---

        prompt_token_est = estimate_tokens(user_prompt)
        response_token_est = estimate_tokens(content or "")
        repetitive_loop = looks_like_repetitive_loop(content or "")

        # Heuristic: response wildly larger than prompt (>= 4x), or loop detected
        oversize = response_token_est >= OVERSIZE_RESPONSE_MULTIPLIER * prompt_token_est
        if oversize or repetitive_loop:
            self.logger.debug(
                "Diag: token_est prompt=%d, response=%d, total≈%d (chars: prompt=%d, response=%d)",
                prompt_token_est,
                response_token_est,
                prompt_token_est + response_token_est,
                len(user_prompt or ""),
                len(content or ""),
            )

            # Ask the AI *once per language* why it might have done this.
            if target_lang not in self._probe_budget_langs:
                self._probe_budget_langs.add(target_lang)
                try:
                    # Build a concise source excerpt and response preview for the question
                    # Limit source items to the same number we asked the model to translate.
                    src_excerpt: Sequence[str] = tuple(src_items[: min(len(src_items), DIAG_MAX_SOURCE_ITEMS)])
                    response_preview = content or ""
                    if len(response_preview) > DIAG_RESPONSE_PREVIEW_CHARS:
                        response_preview = response_preview[:DIAG_RESPONSE_PREVIEW_CHARS] + "…"

                    question = build_oversize_probe_question(
                        lang_code=target_lang,
                        batch_ids=batch_ids,
                        source_items=src_excerpt,
                        response_preview=response_preview,
                        prompt_token_estimate=prompt_token_est,
                        response_token_estimate=response_token_est,
                        repetitive_loop_detected=repetitive_loop,
                    )

                    self.logger.info(
                        "Probing AI for oversized/malformed response (lang=%s, ids=%s)",
                        target_lang,
                        batch_ids,
                    )
                    diag_params = {
                        "model": self.translation_model_name,
                        "messages": cast(
                            Sequence[ChatMsg],
                            [
                                {
                                    "role": "system",
                                    "content": build_oversize_diagnostic_system_prompt(),
                                },
                                {"role": "user", "content": question},
                            ],
                        ),
                        # Diagnostic probe: we only need a short explanation of oversize
                        # behaviour; small cap is sufficient.
                        **build_call_params(
                            self.translation_model_name,
                            max_completion_tokens=MAX_COMPLETION_TOKENS_DIAGNOSTIC,
                            temperature=self.temperature,
                        ),
                    }

                    response = self.client.chat.completions.create(**diag_params)
                    diag_text = (response.choices[0].message.content or "").strip()
                    self.logger.debug(
                        "AI diagnostic explanation (lang=%s, ids=%s): %s",
                        target_lang,
                        batch_ids,
                        snip(diag_text, 400),
                    )
                except Exception as probe_ex:
                    self.logger.debug(
                        "AI diagnostic probe failed (lang=%s, ids=%s): %s",
                        target_lang,
                        batch_ids,
                        probe_ex,
                    )

        # Log the raw AI response for troubleshooting
        self.logger.debug(
            "AI response for batch (lang=%s, items=%d):\n%s",
            target_lang,
            len(src_items),
            content,
        )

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
            self.logger.warning("Rejected model reply (%s): %s [evidence: %s]", err.kind, err.detail, evidence or "-")
            if err.kind == "json_decode":
                self._probe_malformed_json(
                    content=content, src_items=src_items, batch_ids=batch_ids, target_lang=target_lang
                )
                if len(src_items) == 1:
                    try:
                        fallback_txt = self._translate_single_string_fallback(
                            _src_text=src_items[0], target_lang=target_lang, termbase_block=termbase_block
                        )
                    except Exception as fallback_ex:
                        self.logger.debug("Plain-string fallback failed: %s", fallback_ex)
                    else:
                        if content_problem(fallback_txt, src_items[0]) is None:
                            return [{"id": batch_ids[0], "tgt": normalize_markers(fallback_txt)}]
            raise

        # Confident fix: garbled markers (full-width underscores/digits, zero-width joins)
        # become canonical before marker accounting, so they count as present and are restored.
        targets = [normalize_markers(t) for t in targets]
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

    def _record_evidence(self, label: str, payload: dict[str, Any]) -> str | None:
        """Save evidence when a recorder is set. A write failure propagates (visible failure)."""
        if self._evidence is None:
            return None
        return self._evidence.record(label, payload)

    def _translate_single_string_fallback(
        self, *, _src_text: str, target_lang: str, termbase_block: str = "(none)"
    ) -> str:
        """
        Minimal escape hatch for repeated JSON truncation in size=1 strict retries.
        Returns ONLY a translated string; caller will wrap into JSON.
        """
        sys, usr = build_single_string_fallback_prompt(target_lang, _src_text, termbase_block)
        params = {
            "model": self.translation_model_name,
            "messages": cast(
                Sequence[ChatMsg],
                [
                    {"role": "system", "content": sys},
                    {"role": "user", "content": usr},
                ],
            ),
            # Fallback returns a single translated string only; small cap is enough.
            **build_call_params(
                self.translation_model_name,
                max_completion_tokens=MAX_COMPLETION_TOKENS_FALLBACK,
                temperature=self.temperature,
            ),
        }

        resp = self.client.chat.completions.create(**params)
        out = (resp.choices[0].message.content or "").strip()
        # Be defensive about accidental quoting
        if (out.startswith('"') and out.endswith('"')) or (out.startswith("'") and out.endswith("'")):
            out = out[1:-1].strip()
        return out

    # ---------- Helpers ----------

    # Removed: no backward compatibility; single cps_cap is required in config.

    @staticmethod
    def _render_items_for_prompt(ids: list[int], texts: list[str]) -> str:
        rows = []
        for i, t in zip(ids, texts, strict=True):
            clean = (t or "").replace("\n", " ").replace("{", "{{").replace("}", "}}").strip()
            rows.append(f"{i}) {clean}")
        return "\n".join(rows)

    def _translate_with_simple_shape_lock(
        self,
        src_items: list[str],
        target_lang: str,
        termbase: Mapping[str, str],
        batch_ids: list[int],
        logger: LoggerLike,
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        """
        Bounded, iterative shape-lock:
        - Try the full batch once.
        - On decode/shape failure, split into halves up to _MAX_SPLIT_DEPTH.
        - For single-item segments, allow up to _MAX_JSON_RETRIES_PER_SEGMENT micro-retries
          with tiny exponential backoff.
        - Hard-stop via a simple per-run circuit breaker to avoid infinite loops.
        Always returns a list of length == len(src_items), emitting empty targets for
        unrecoverable cues (the evaluator will flag them).
        """
        total = len(src_items)
        if total == 0:
            return []

        results: list[dict[str, Any] | None] = [None] * total
        transient_retry = 0

        # Queue holds (start, end, depth, retries)
        work_q: deque[tuple[int, int, int, int]] = deque()
        work_q.append((0, total, 0, 0))

        # Guard maximum iterations to ensure termination
        max_iterations = total * (self._MAX_SPLIT_DEPTH + 1) * (self._MAX_JSON_RETRIES_PER_SEGMENT + 1) + 10
        iterations = 0

        while work_q:
            iterations += 1
            if iterations > max_iterations:
                logger.error(
                    "Shape-lock guard tripped; emitting empties for remaining %d item(s).",
                    sum(e - s for s, e, _, _ in work_q),
                )
                # Emit empties for all remaining pieces
                while work_q:
                    start, end, _, _ = work_q.popleft()
                    seg_ids = batch_ids[start:end]
                    for i, cue_id in enumerate(seg_ids, start=start):
                        results[i] = {"id": cue_id, "tgt": ""}
                break

            # Fast-exit: if model was already flagged invalid, emit empties for all remaining work
            if self._model_invalid:
                while work_q:
                    s, e, _, _ = work_q.popleft()
                    for i, cue_id in enumerate(batch_ids[s:e], start=s):
                        results[i] = {"id": cue_id, "tgt": ""}
                break

            start, end, depth, retries = work_q.popleft()
            seg_src = src_items[start:end]
            seg_ids = batch_ids[start:end]

            try:
                items = self._translate_batch_json(
                    src_items=seg_src,
                    target_lang=target_lang,
                    termbase=termbase,
                    batch_ids=seg_ids,
                    strict=strict,
                )
                for offset, obj in enumerate(items):
                    results[start + offset] = {"id": obj["id"], "tgt": obj["tgt"]}
                self._consecutive_decode_failures = 0  # reset breaker on success
                transient_retry = 0
                self._emit_retry_status("")
                continue

            except NotFoundError as ex:
                self._model_invalid = True
                logger.error(
                    "Invalid translation model '%s': %s. Check the translator model name in your settings.",
                    self.translation_model_name,
                    ex,
                )
                raise RuntimeError(
                    f"Invalid translation model '{self.translation_model_name}'. Check the translator model name in your settings. "
                    f"Valid examples: gpt-4o-mini, gpt-4o, gpt-4.1-mini, gpt-5-mini"
                ) from ex

            except (AuthenticationError, PermissionDeniedError):
                logger.error("Authentication failed: API key or permissions invalid.")
                raise

            except (
                APIConnectionError,
                APITimeoutError,
                RateLimitError,
            ) as ex:
                if is_quota_error(ex):
                    raise
                transient_retry += 1
                if transient_retry > TRANSLATION_MAX_CONNECTION_RETRIES:
                    logger.error(
                        "Transient API retries exhausted after %s attempts: %s",
                        TRANSLATION_MAX_CONNECTION_RETRIES,
                        ex,
                    )
                    self._emit_retry_status("")
                    raise

                delay = compute_retry_delay(
                    transient_retry,
                    base=TRANSLATION_CONNECTION_RETRY_BASE_S,
                    cap=TRANSLATION_CONNECTION_RETRY_CAP_S,
                    retry_after=parse_retry_after(ex),
                    max_total=TRANSLATION_CONNECTION_RETRY_CAP_S * 2,
                )
                logger.warning(
                    "Transient API error. Retrying in %.1fs (attempt %s/%s): %s",
                    delay,
                    transient_retry,
                    TRANSLATION_MAX_CONNECTION_RETRIES,
                    ex,
                )
                if transient_retry >= 3:
                    status_msg = (
                        f"Connection interrupted — retrying every {int(delay)}s "
                        f"(attempt {transient_retry}/{TRANSLATION_MAX_CONNECTION_RETRIES})..."
                    )
                else:
                    status_msg = (
                        f"Connection issue, retrying in {int(delay)}s "
                        f"(attempt {transient_retry}/{TRANSLATION_MAX_CONNECTION_RETRIES})..."
                    )
                self._emit_retry_status(status_msg)
                time.sleep(delay)
                work_q.appendleft((start, end, depth, retries))
                continue

            except Exception as ex:
                self._consecutive_decode_failures += 1
                logger.info(
                    "Shape-lock failure (size=%d depth=%d retries=%d): %s",
                    len(seg_src),
                    depth,
                    retries,
                    ex,
                )

                # Circuit breaker: too many failures in a row → emit empties and stop
                if self._consecutive_decode_failures >= self._MAX_CONSECUTIVE_DECODE_FAILURES:
                    logger.error(
                        "Circuit breaker hit after %d consecutive failures; emitting empties for remaining segments.",
                        self._consecutive_decode_failures,
                    )
                    # Current segment empties
                    for i, cue_id in enumerate(seg_ids, start=start):
                        results[i] = {"id": cue_id, "tgt": ""}
                    # Remaining queue segments empties
                    while work_q:
                        s2, e2, _, _ = work_q.popleft()
                        for i2, cue_id in enumerate(batch_ids[s2:e2], start=s2):
                            results[i2] = {"id": cue_id, "tgt": ""}
                    break

                seg_len = len(seg_src)
                if seg_len == 1:
                    # Single item micro-retry with tiny backoff, capped
                    if retries < self._MAX_JSON_RETRIES_PER_SEGMENT:
                        backoff = min(
                            self._MICRO_BACKOFF_CAP_S,
                            self._MICRO_BACKOFF_BASE_S * (2**retries),
                        )
                        # jitter ±50ms
                        time.sleep(
                            max(0.0, backoff + random.uniform(-0.05, 0.05))  # nosec B311
                        )
                        work_q.appendleft((start, end, depth, retries + 1))
                    else:
                        logger.warning(
                            "Giving up on cue id=%s after %d retries; leaving empty.",
                            seg_ids[0],
                            retries,
                        )
                        results[start] = {"id": seg_ids[0], "tgt": ""}
                    continue

                # Split into halves if depth budget remains; otherwise fall back to singles
                if depth < self._MAX_SPLIT_DEPTH:
                    mid = start + (seg_len // 2)
                    # Process left first to preserve natural order in logging
                    work_q.appendleft((mid, end, depth + 1, 0))
                    work_q.appendleft((start, mid, depth + 1, 0))
                else:
                    # Enqueue each item singly with fresh retry budget
                    for i in range(end - 1, start - 1, -1):
                        work_q.appendleft((i, i + 1, depth, 0))

        # Ensure all slots are filled
        for i, val in enumerate(results):
            if val is None:
                results[i] = {"id": batch_ids[i], "tgt": ""}
        return results  # type: ignore[return-value]
