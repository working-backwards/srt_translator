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


def _config(tmp_path, dnt=("Acme",), error_policy="BOUNDED"):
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
        error_policy=error_policy,
    )


def _run(cfg):
    return translate_srt_files(file_paths=[str(next(iter(cfg.files)))], config=cfg)


def _factory(text, items):
    """Stub translator. `items` is a list of ReviewItems or a callable(evidence_dir) returning one."""

    def factory(**_kwargs):
        class Stub:
            def translate_file(self, *, input_filepath, output_filepath, target_lang, evidence_dir=None, **_):
                Path(output_filepath).parent.mkdir(parents=True, exist_ok=True)
                Path(output_filepath).write_text(text, encoding="utf-8")
                found = list(items(evidence_dir) if callable(items) else items)
                return FileOutcome("needs_review" if found else "clean", found, text)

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


GAPPED = SRC.replace("2\n00:00:02", "4\n00:00:02")
OFFSET = (
    "5\n00:00:01,000 --> 00:00:02,000\nHello Acme\n\n"
    "6\n00:00:02,000 --> 00:00:03,000\nBye\n\n"
    "7\n00:00:03,000 --> 00:00:04,000\nAgain\n"
)


def _renumbered(srt_text):
    """The translator's output: same cues and timings, renumbered 1..N."""
    from srt_translator.core.translator.translator import parse_srt, render_srt

    return render_srt(parse_srt(srt_text))


def test_verify_saved_file_compares_by_position_for_gapped_numbering(tmp_path):
    src = tmp_path / "s.srt"
    src.write_text(GAPPED, encoding="utf-8")
    saved = tmp_path / "t.srt"
    written = _renumbered(GAPPED.replace("Hello", "Hola"))
    saved.write_text(written, encoding="utf-8")
    assert verify_saved_file(saved, src, written) == (True, [])
    saved.write_text(written.replace("Bye", "Adiós"), encoding="utf-8")
    ok, items = verify_saved_file(saved, src, written)
    assert ok and [(i.cue_id, i.reason) for i in items] == [(4, "changed_after_write")]


def test_verify_saved_file_reports_source_number_for_offset_numbering(tmp_path):
    src = tmp_path / "s.srt"
    src.write_text(OFFSET, encoding="utf-8")
    saved = tmp_path / "t.srt"
    written = _renumbered(OFFSET.replace("Again", "Otra __DNT_TERM_0__"))
    saved.write_text(written, encoding="utf-8")
    ok, items = verify_saved_file(saved, src, written)
    assert ok and [(i.cue_id, i.reason) for i in items] == [(7, "marker_left_in_output")]


def test_verify_saved_file_flags_garbled_leftover_marker(tmp_path):
    src = tmp_path / "s.srt"
    src.write_text(SRC, encoding="utf-8")
    saved = tmp_path / "t.srt"
    written = SRC.replace("Hello Acme", "Hola \uff3f\uff3fDNT\uff3fTERM\uff3f\uff10\uff3f\uff3f")
    saved.write_text(written, encoding="utf-8")
    ok, items = verify_saved_file(saved, src, written)
    assert ok and [(i.cue_id, i.reason) for i in items] == [(1, "marker_left_in_output")]


def test_clean_run_on_gapped_source_is_success(tmp_path):
    cfg = _config(tmp_path)
    src = next(iter(cfg.files))
    src.write_text(GAPPED, encoding="utf-8")
    with patch("srt_translator.core.main.SRTTranslator", side_effect=_factory(_renumbered(GAPPED), [])):
        summary = _run(cfg)
    assert summary["failed_languages"] == []
    assert summary["successful_languages"][0]["status"] == "success"
    assert summary["needs_review_count"] == 0


def test_needs_review_list_written_and_language_not_failed(tmp_path):
    cfg = _config(tmp_path)

    def items(evidence_dir):
        evidence = str(Path(evidence_dir) / "0001-non-clean-attempt.json")
        return [ReviewItem(1, "name_moved_in", (2,), evidence, "Acme belongs to cue 2")]

    with patch("srt_translator.core.main.SRTTranslator", side_effect=_factory(SRC, items)):
        summary = _run(cfg)
    assert summary["failed_languages"] == []
    assert summary["successful_languages"][0]["status"] == "needs_review"
    assert summary["needs_review_count"] == 1
    data = json.loads(Path(summary["needs_review_path"]).read_text(encoding="utf-8"))
    assert data["count"] == 1
    assert data["items"][0]["file"] == "es/input - ES.srt"
    assert data["items"][0]["reason"] == "name_moved_in"
    # evidence is relative to the batch folder (no local username), with forward slashes
    assert data["items"][0]["evidence"] == "artifacts/integrity/es/input/0001-non-clean-attempt.json"


def test_clean_run_writes_empty_list(tmp_path):
    with patch("srt_translator.core.main.SRTTranslator", side_effect=_factory(SRC, [])):
        summary = _run(_config(tmp_path))
    assert summary["needs_review_count"] == 0
    assert json.loads(Path(summary["needs_review_path"]).read_text(encoding="utf-8"))["items"] == []


def test_leftover_marker_in_saved_file_is_flagged_and_kept(tmp_path):
    leftover = SRC.replace("Hello Acme", "Hola __DNT_TERM_0__")
    with patch("srt_translator.core.main.SRTTranslator", side_effect=_factory(leftover, [])):
        summary = _run(_config(tmp_path))
    data = json.loads(Path(summary["needs_review_path"]).read_text(encoding="utf-8"))
    assert {(i["cue_id"], i["reason"]) for i in data["items"]} == {(1, "marker_left_in_output")}
    assert data["items"][0]["evidence"] is None
    assert summary["successful_languages"][0]["status"] == "needs_review"
    saved = Path(summary["batch_directory"]) / "es" / "input - ES.srt"
    assert saved.read_text(encoding="utf-8") == leftover  # nothing rewrites the delivered file


def test_strict_policy_fails_language_on_final_check_items(tmp_path):
    leftover = SRC.replace("Hello Acme", "Hola __DNT_TERM_0__")
    with patch("srt_translator.core.main.SRTTranslator", side_effect=_factory(leftover, [])):
        summary = _run(_config(tmp_path, error_policy="STRICT"))
    assert summary["successful_languages"] == []
    failed = summary["failed_languages"]
    assert [(f["code"], f["error_type"]) for f in failed] == [("es", "IntegrityFailure")]
    assert "STRICT" in failed[0]["message"]
    assert summary["needs_review_count"] == 0  # a failed language's files are not delivered


def test_review_list_write_failure_is_reported(tmp_path):
    with (
        patch("srt_translator.core.main.SRTTranslator", side_effect=_factory(SRC, [])),
        patch("srt_translator.core.main._write_needs_review", side_effect=OSError("disk full")),
    ):
        summary = _run(_config(tmp_path))
    assert summary["review_list_error"] == "disk full"


def test_unreadable_saved_file_is_failed_language_not_abort(tmp_path):
    with (
        patch("srt_translator.core.main.SRTTranslator", side_effect=_factory(SRC, [])),
        patch("srt_translator.core.main.verify_saved_file", side_effect=OSError("gone")),
    ):
        summary = _run(_config(tmp_path))
    assert summary["successful_languages"] == []
    assert summary["failed_languages"][0]["code"] == "es"
    assert summary["failed_languages"][0]["error_type"] == "IntegrityFailure"
    assert Path(summary["needs_review_path"]).exists()


def test_overall_status():
    from srt_translator.api import overall_status

    base = {"successes": 1, "errors": 0, "needs_review_count": 0, "cancelled": False, "review_list_error": None}
    assert overall_status(base) == "success"
    assert overall_status({**base, "needs_review_count": 3}) == "partial"
    assert overall_status({**base, "errors": 1}) == "partial"
    assert overall_status({**base, "successes": 0, "errors": 1}) == "failed"
    assert overall_status({**base, "review_list_error": "disk full"}) == "failed"
    assert overall_status({**base, "cancelled": True}) == "cancelled"
