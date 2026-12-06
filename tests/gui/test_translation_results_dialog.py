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
    results = {
        "successful_languages": [{"code": "es", "status": "success"}],
        "failed_languages": [],
        "needs_review_count": 0,
        "output_directory": "out",
    }
    title, body = summary_message(results)
    assert title == "Translation Complete"
    assert "need review" not in body


def test_summary_message_failure_with_review():
    results = {
        "successful_languages": [],
        "failed_languages": [{"code": "fr", "error_type": "APITimeoutError"}],
        "needs_review_count": 2,
        "output_directory": "out",
    }
    title, body = summary_message(results)
    assert title == "Translation Complete with Errors"
    assert "2 cues need review" in body


def test_summary_message_review_list_write_failure():
    results = {
        "successful_languages": [{"code": "zh-Hans", "status": "needs_review"}],
        "failed_languages": [],
        "needs_review_count": 8,
        "review_list_error": "disk full",
        "output_directory": "out",
    }
    title, body = summary_message(results)
    assert title != "Translation Complete"
    assert "disk full" in body
    assert "could not be written" in body
    assert "See needs_review.json" not in body
