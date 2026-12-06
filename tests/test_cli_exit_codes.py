"""Pin the CLI exit-code contract: 0 = clean, 1 = any failure, 2 = needs review."""

import pytest

from srt_translator.cli import app


def _run_cli(monkeypatch, tmp_path, result=None, raw_error=None):
    (tmp_path / "a.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHi\n", encoding="utf-8")

    def fake_collect():
        if raw_error:
            raise raw_error
        return {
            "target_languages": {"Spanish": "es"},
            "output_directory": str(tmp_path / "out"),
            "input_directory": str(tmp_path),
            "api_key": "sk-test",
            "model_name": "gpt-4o-mini",
        }

    class FakeTranslator:
        def __init__(self, cfg):
            pass

        def run(self):
            return result

    monkeypatch.setattr("srt_translator.cli.config_loader.collect_cli_raw", fake_collect)
    monkeypatch.setattr("srt_translator.api.Translator", FakeTranslator)
    return app.main([])


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        ({"status": "success", "failed": 0, "needs_review_count": 0}, 0),
        ({"status": "partial", "failed": 0, "needs_review_count": 3, "needs_review_path": "x"}, 2),
        ({"status": "failed", "failed": 1, "needs_review_count": 0}, 1),
        ({"status": "failed", "failed": 0, "needs_review_count": 3}, 1),
        ({"status": "partial", "failed": 1, "needs_review_count": 3}, 1),
    ],
)
def test_exit_code_contract(monkeypatch, tmp_path, result, expected):
    assert _run_cli(monkeypatch, tmp_path, result=result) == expected


def test_configuration_error_is_a_failure_not_needs_review(monkeypatch, tmp_path):
    assert _run_cli(monkeypatch, tmp_path, raw_error=ValueError("bad config")) == 1
