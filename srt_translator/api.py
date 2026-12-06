from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from srt_translator.core.config.models import TranslationConfig


def overall_status(summary: Mapping[str, Any]) -> str:
    """Collapse a run summary into success / partial / failed / cancelled."""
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


class Translator:
    """Facade class for running translations from GUI/CLI."""

    def __init__(self, config: TranslationConfig):
        self.config = config

    def run(self) -> dict[str, Any]:
        """Run the translation and return results."""
        try:
            # Run the translation and get summary
            summary = self.config.run()

            status = overall_status(summary)

            # Return results in format expected by GUI
            return {
                "status": status,
                "message": _MESSAGES[status],
                "completed": summary["successes"],
                "failed": summary["errors"],
                "total_files": summary["total_files"],
                "output_directory": str(self.config.output_directory),  # Include actual output directory
                "successful_languages": summary["successful_languages"],
                "failed_languages": summary["failed_languages"],
                "batch_directory": summary["batch_directory"],
                "cancelled": summary.get("cancelled", False),
                "needs_review_count": summary.get("needs_review_count", 0),
                "needs_review_path": summary.get("needs_review_path"),
                "review_list_error": summary.get("review_list_error"),
            }
        except Exception as e:
            logging.error("Translation failed: %s", e)
            raise
