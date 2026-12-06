#!/usr/bin/env python3
"""
Main module for SRT Translator.
Provides the core translation functionality for both CLI and GUI interfaces.
"""

import json
import logging
import os
from datetime import datetime
from pathlib import Path

from openai import APIConnectionError, AuthenticationError, PermissionDeniedError, RateLimitError

from srt_translator import __version__
from srt_translator.core.config.language_config import LanguageConfig
from srt_translator.core.config.models import SummaryDict, TranslationConfig
from srt_translator.core.final_check import verify_saved_file
from srt_translator.core.retry import is_quota_error
from srt_translator.core.translator.integrity import FileOutcome
from srt_translator.core.translator.translator import SRTTranslator

# Do not configure logging at import time. The caller (GUI worker or CLI entrypoint)
# is responsible for initializing logging via setup_logging().


def _write_needs_review(batch_dir: str, items: list[dict]) -> str:
    path = os.path.join(batch_dir, "needs_review.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "count": len(items), "items": items}, f, ensure_ascii=False, indent=2)
    return path


def _relative_evidence(evidence: str | None, batch_dir: str) -> str | None:
    """Evidence path relative to the batch folder, with forward slashes, so a shared
    needs_review.json does not expose local paths. None stays None."""
    if not evidence:
        return None
    try:
        return Path(os.path.relpath(evidence, batch_dir)).as_posix()
    except ValueError:  # e.g. a different drive on Windows
        return Path(evidence).name


def _fail_language(
    successful_languages: list[dict],
    failed_languages: list[dict],
    lang_name: str,
    lang_code: str,
    message: str,
) -> None:
    """Move a language from successful to failed after a final-check failure."""
    successful_languages[:] = [e for e in successful_languages if e["code"] != lang_code]
    failed_languages.append(
        {
            "language": lang_name,
            "code": lang_code,
            "error_type": "IntegrityFailure",
            "message": message,
        }
    )


def translate_srt_files(
    file_paths: list[str],
    config: TranslationConfig,
    retry_status_callback=None,
    stop_check=None,
    on_language_done=None,
    *,
    logger: logging.Logger | None = None,
) -> SummaryDict:
    """
    Translate SRT files to multiple target languages.

    Args:
        file_paths: List of SRT file paths to translate
        config: Translation configuration object
        logger: Logger instance (optional)

    Returns:
        SummaryDict: Summary of translation results
    """
    #  Moved this check to the very top, Immediate RuntimeError — no side effects, cleaner filesystem.
    if not config.language_policies:
        raise RuntimeError(
            "Missing language_policies in TranslationConfig. "
            "Entry points (GUI/CLI) must load languages.json and inject the policy."
        )

    # Always logs to file + INFO-level messages appear in log file.
    if logger is None:
        logger = logging.getLogger(__name__)
        logger.setLevel(logging.INFO)

    # Create batch directory with timestamp inside the configured output directory
    timestamp = datetime.now()
    ts_str = timestamp.strftime("%Y%m%d_%H%M%S_%z")
    # Convert Path to string for os.path.join compatibility
    output_dir_str = str(config.output_directory)
    batch_dir = os.path.join(output_dir_str, f"translation-batch-{ts_str}")
    os.makedirs(batch_dir, exist_ok=True)

    # Set up logging
    log_file = os.path.join(batch_dir, f"translation_issues_{ts_str}.log")
    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    try:
        logger.info("Batch folder: %s", batch_dir)
        logger.info("Log file: %s", log_file)
        logger.info("Translating with per-language batch sizes from injected policies")

        # Stage 3: the core must not read languages.json directly.
        # Language policy is injected by GUI/CLI loaders via config.language_policies.

        language_config = LanguageConfig(config.language_policies)

        # clear errors if codes() missing.
        num_langs = len(language_config.codes())
        logger.info("Language policy injected (languages=%d)", num_langs)

        # === Same-language guard: drop targets that match detected source ===
        # Note: We do NOT mutate the caller's config object (it's frozen).
        # Instead, we compute active_target_languages for this run and use that throughout.
        source_lang = getattr(config, "source_language", None)
        source_code = None

        if source_lang is not None and isinstance(source_lang, dict):
            source_code = (source_lang.get("normalized_code") or source_lang.get("detected_code") or "").strip()

        # Sentence-aware batching keys off the SOURCE language (a source-side decision).
        # Use None for a mixed-language source so batching falls back to a generic terminator set.
        batching_source_code = source_code or None
        if isinstance(source_lang, dict) and source_lang.get("mixed"):
            batching_source_code = None

        # Compute the active target languages for this run without mutating config
        if source_code:
            # Compare case-insensitively against requested target codes
            keep = {
                name: code
                for name, code in config.target_languages.items()
                if (code or "").strip().lower() != source_code.lower()
            }
            if len(keep) != len(config.target_languages):
                logger.warning(
                    "Dropping target identical to detected source (%s); %s target(s) removed.",
                    source_code,
                    len(config.target_languages) - len(keep),
                )
            active_target_languages = keep
        else:
            active_target_languages = config.target_languages

        if source_lang and isinstance(source_lang, dict) and source_lang.get("mixed"):
            logger.warning("Detected mixed-language source; proceeding with dominant language.")

        # Process each target language
        successful_translations = 0
        total_operations = 0

        successful_languages = []
        failed_languages = []
        cancelled = False
        # (lang_name, lang_code, source path, output path, outcome)
        outcomes: list[tuple[str, str, str, str, FileOutcome]] = []

        for lang_name, lang_code in active_target_languages.items():
            if stop_check is not None and stop_check():
                logger.info("Translation cancelled by user before language: %s", lang_name)
                cancelled = True
                break

            if not lang_code:
                logger.warning("Skipping language '%s' with empty code", lang_name)
                continue

            total_operations += 1
            logger.info(
                "translated by %s / %s - %s → %s",
                total_operations,
                len(active_target_languages),
                os.path.basename(file_paths[0]),
                lang_name,
            )

            try:
                # Create translator instance with per-language batch size
                batch_size_for_lang = language_config.get_target_batch_size(lang_code)
                translator = SRTTranslator(
                    dnt_terms=config.dnt_terms,
                    termbase=config.termbase.get(lang_code, {}),
                    api_key=config.api_key,
                    translation_model_name=config.translation_model_name,
                    batch_size=batch_size_for_lang,
                    logger=logger,
                    error_policy=config.error_policy,  # Pass error policy
                    language_config=language_config,  # Pass language configuration
                    tone=config.tone,  # Pass tone setting
                    source_lang=batching_source_code,
                    retry_status_callback=retry_status_callback,
                    stop_check=stop_check,
                )
                logger.info(
                    "Language run: %s (%s) batch_size=%d cps_cap=%s apostrophe_allowed=%s tone=%s",
                    lang_name,
                    lang_code,
                    batch_size_for_lang,
                    language_config.get_cps_cap(lang_code),
                    language_config.allows_placeholder_apostrophe(lang_code),
                    config.tone,
                )

                # Translate files for this language
                for file_path in file_paths:
                    # Create output filename with language suffix
                    file_base, file_ext = os.path.splitext(os.path.basename(file_path))
                    output_filename = f"{file_base} - {lang_code.upper()}{file_ext}"
                    # Write files inside the batch directory structure
                    output_filepath = os.path.join(batch_dir, lang_code, output_filename)

                    # Ensure output directory exists
                    os.makedirs(os.path.dirname(output_filepath), exist_ok=True)

                    # Translate the file
                    outcome = translator.translate_file(
                        input_filepath=file_path,
                        output_filepath=output_filepath,
                        target_lang=lang_code,
                        evidence_dir=os.path.join(batch_dir, "artifacts", "integrity", lang_code, file_base),
                    )
                    outcomes.append((lang_name, lang_code, file_path, output_filepath, outcome))

                successful_translations += 1
                lang_status = (
                    "needs_review"
                    if any(o.status == "needs_review" for (_n, c, _s, _p, o) in outcomes if c == lang_code)
                    else "success"
                )
                successful_languages.append({"language": lang_name, "code": lang_code, "status": lang_status})
                logger.info("Successfully translated to %s", lang_name)
                if on_language_done is not None:
                    try:
                        on_language_done()
                    except Exception:
                        logger.exception("on_language_done callback raised; ignoring")

            except (AuthenticationError, PermissionDeniedError):
                logger.error(
                    "Authentication failed for %s.",
                    lang_name,
                )
                raise

            except RuntimeError as e:
                if "Invalid translation model" in str(e):
                    logger.error("Fatal model configuration error for %s: %s", lang_name, e)
                    raise
                logger.error(
                    "Translation failed for %s: %s",
                    lang_name,
                    e,
                )
                failed_languages.append(
                    {
                        "language": lang_name,
                        "code": lang_code,
                        "error_type": type(e).__name__,
                        "message": str(e),
                        "retryable": True,
                    }
                )
                continue

            except RateLimitError as e:
                if is_quota_error(e):
                    logger.error(
                        "OpenAI quota exhausted for %s: %s",
                        lang_name,
                        e,
                    )
                    raise

                # Soft/transient throttling → track per-language failure
                logger.error(
                    "Rate limit while translating to %s: %s",
                    lang_name,
                    e,
                )

                failed_languages.append(
                    {
                        "language": lang_name,
                        "code": lang_code,
                        "error_type": type(e).__name__,
                        "message": str(e),
                    }
                )
                continue

            except APIConnectionError as e:
                logger.error(
                    "Internet connection lost for %s: %s",
                    lang_name,
                    e,
                )
                raise

            except Exception as e:
                logger.error("Failed to translate to %s: %s", lang_name, e)
                failed_languages.append(
                    {
                        "language": lang_name,
                        "code": lang_code,
                        "error_type": type(e).__name__,
                        "message": str(e),
                    }
                )
                continue

        # Write AI config manifest
        try:
            # Collect the actual batch sizes used for each language
            language_batch_sizes = {}
            for _lang_name, lang_code in active_target_languages.items():
                # Record batch size for each processed language
                if lang_code:
                    try:
                        language_batch_sizes[lang_code] = language_config.get_target_batch_size(lang_code)
                    except Exception:
                        language_batch_sizes[lang_code] = 5

            manifest_data = {
                "version": __version__,
                "timestamp": ts_str,
                "mode": config.mode,
                "source_files": [os.path.basename(f) for f in file_paths],
                "target_languages": list(active_target_languages.values()),
                # Convert immutable config containers to JSON-friendly types:
                # - dnt_terms: tuple -> list (json.dump can't serialize tuple directly)
                # - termbase: MappingProxyType (nested) -> dict of dicts
                "dnt_terms": list(config.dnt_terms),
                "termbase": {lang: dict(entries) for lang, entries in config.termbase.items()},
                # Persist source language so evaluation is reproducible from
                # artifacts alone. Shape matches what TranslationConfig holds
                # (detected_code/normalized_code/normalized_name keys); the
                # eval reader at runner.py:_extract_source_language unpacks
                # those keys back into {code, name}.
                "source_language": dict(config.source_language) if config.source_language else {},
                "language_batch_sizes": language_batch_sizes,
                "temperature": config.temperature,
                "tone": config.tone,
                "translation_model_name": config.translation_model_name,
            }

            # Write ai_config.json directly to artifacts directory
            artifacts_dir = os.path.join(batch_dir, "artifacts")
            os.makedirs(artifacts_dir, exist_ok=True)
            manifest_path = os.path.join(artifacts_dir, "ai_config.json")
            with open(manifest_path, "w", encoding="utf-8") as f:
                json.dump(manifest_data, f, ensure_ascii=False, indent=2)

            with open(os.path.join(artifacts_dir, "dnt.json"), "w", encoding="utf-8") as f:
                json.dump(list(config.dnt_terms), f, ensure_ascii=False, indent=2)

            with open(os.path.join(artifacts_dir, "termbase.json"), "w", encoding="utf-8") as f:
                json.dump(
                    {lang: dict(entries) for lang, entries in config.termbase.items()},
                    f,
                    ensure_ascii=False,
                    indent=2,
                )

            logger.info("Wrote artifacts: ai_config.json, dnt.json, termbase.json")

        except Exception as e:
            logger.warning("Failed to write AI config manifest: %s", e)

        # Artifacts directory already created above

        # Create originals directory and copy source files for evaluation
        originals_dir = os.path.join(batch_dir, "originals")
        os.makedirs(originals_dir, exist_ok=True)

        # Copy source files to originals directory for evaluation pairing
        for file_path in file_paths:
            try:
                import shutil

                shutil.copy2(file_path, os.path.join(originals_dir, os.path.basename(file_path)))
                logger.info("Copied source file to originals: %s", os.path.basename(file_path))
            except Exception as e:
                logger.warning("Failed to copy source file %s: %s", file_path, e)

        # Per-language artifacts are now handled by the evaluation system
        # The core translation focuses only on translation, not artifact creation

        # Batch-level artifacts are now handled by the evaluation system
        # The core translation focuses only on translation, not artifact creation

        # Final check on the saved files
        review_rows: list[dict] = []
        for lang_name, lang_code, src_path, out_path, outcome in outcomes:
            if any(e["code"] == lang_code for e in failed_languages):
                continue  # language already failed; its partial files are not delivered
            rel = f"{lang_code}/{os.path.basename(out_path)}"
            try:
                ok, extra = verify_saved_file(Path(out_path), Path(src_path), outcome.written_text)
            except (OSError, ValueError) as e:
                logger.error("Final check could not read %s: %s", rel, e)
                _fail_language(
                    successful_languages,
                    failed_languages,
                    lang_name,
                    lang_code,
                    f"final check could not read saved file {rel}: {e}",
                )
                continue
            if not ok:
                logger.error("Saved file failed the structural check: %s", rel)
                _fail_language(
                    successful_languages,
                    failed_languages,
                    lang_name,
                    lang_code,
                    f"saved file structure differs from source: {rel}",
                )
                continue
            if extra and str(config.error_policy).upper() == "STRICT":
                logger.error("Final check found %d cue(s) needing review in %s under STRICT", len(extra), rel)
                _fail_language(
                    successful_languages,
                    failed_languages,
                    lang_name,
                    lang_code,
                    f"final check: {len(extra)} cue(s) need review in {rel} and error_policy is STRICT",
                )
                continue
            items = list(outcome.review_items) + extra
            if items:
                for entry in successful_languages:
                    if entry["code"] == lang_code:
                        entry["status"] = "needs_review"
            for i in items:
                row = i.to_dict(file=rel, language=lang_code)
                row["evidence"] = _relative_evidence(i.evidence, batch_dir)
                review_rows.append(row)
        successful_translations = len(successful_languages)
        needs_review_path: str | None = None
        review_list_error: str | None = None
        try:
            needs_review_path = _write_needs_review(batch_dir, review_rows)
            logger.info("Cues needing review: %d (%s)", len(review_rows), needs_review_path)
        except OSError as e:
            review_list_error = str(e)
            logger.error("Failed to write needs_review.json: %s", e)

        # Print summary - compact readable summary at end of log.
        logger.info(" === Translation Summary ===")
        logger.info("Files processed: %s", len(file_paths))
        logger.info("Languages processed: %s", len(active_target_languages))
        logger.info("Total translation operations: %s", total_operations)
        logger.info("Successful translations: %s", successful_translations)
        logger.info("Failed translations: %s", total_operations - successful_translations)
        logger.info("==========================")
    finally:
        # Each batch run logs only once, cleanly.
        logger.removeHandler(file_handler)
        file_handler.close()

    # Return summary of translation results with batch directory
    return {
        "total_files": len(file_paths),
        "unique_languages": len(active_target_languages),
        "total_operations": total_operations,
        "successes": successful_translations,
        "skipped": 0,
        "errors": total_operations - successful_translations,
        "error_details": [],
        "successful_languages": successful_languages,
        "failed_languages": failed_languages,
        "batch_directory": batch_dir,  # Include batch directory for evaluation
        "cancelled": cancelled,
        "needs_review_count": len(review_rows),
        "needs_review_path": needs_review_path,
        "review_list_error": review_list_error,
    }
