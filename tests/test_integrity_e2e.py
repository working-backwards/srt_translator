"""End-to-end integrity tests: the real SRTTranslator driven through translate_srt_files.

Only the OpenAI client is faked. It answers each request by the cue ids listed under
"INPUT ITEMS:" in the prompt, so whole-batch requests, split segments and recovery
requests all get consistent replies. Synthetic text only.
"""

import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from srt_translator.core.config.models import LogMode, TranslationConfig
from srt_translator.core.main import translate_srt_files
from srt_translator.core.translator.translator import parse_srt

SRC_567 = (
    "5\n00:00:01,000 --> 00:00:02,000\nWe tried hard\n\n"
    "6\n00:00:02,000 --> 00:00:03,000\nto reach\n\n"
    "7\n00:00:03,000 --> 00:00:04,000\nAcme customers.\n"
)
SRC_124 = (
    "1\n00:00:01,000 --> 00:00:02,000\nWe tried hard\n\n"
    "2\n00:00:02,000 --> 00:00:03,000\nto reach\n\n"
    "4\n00:00:03,000 --> 00:00:04,000\nAcme customers.\n"
)
SRC_123 = SRC_124.replace("4\n00:00:03", "3\n00:00:03")
M = "__DNT_TERM_0__"
_ITEM_LINE = re.compile(r"^(\d+)\) ", re.MULTILINE)


def _fake_openai(targets: dict[int, str], calls: list[list[int]]):
    """A stand-in for openai.OpenAI that answers every request from `targets` by cue id."""

    def factory(**_kwargs):
        def create(**kwargs):
            user = kwargs["messages"][-1]["content"]
            ids = [int(i) for i in _ITEM_LINE.findall(user.split("INPUT ITEMS:", 1)[-1])]
            calls.append(ids)
            content = json.dumps({"items": [{"id": i, "tgt": targets[i]} for i in ids]})
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    return factory


def _run(tmp_path, srt_text: str, targets: dict[int, str]):
    src = tmp_path / "in.srt"
    src.write_text(srt_text, encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    cfg = TranslationConfig(
        target_languages={"Spanish": "es"},
        output_directory=out,
        api_key="sk-test",
        log_mode=LogMode.STANDARD,
        mode="GUI",
        files=(src,),
        dnt_terms=("Acme",),
        language_policies={
            "policy_defaults": {"target_batch_size": 5, "max_batch_size": 10, "allow_placeholder_apostrophe": True},
            "languages": {"es": {"name": "Spanish", "cps_cap": 40}},
        },
    )
    calls: list[list[int]] = []
    with (
        patch("srt_translator.core.translator.translator.OpenAI", side_effect=_fake_openai(targets, calls)),
        patch("srt_translator.core.translator.translator.time.sleep"),
    ):
        summary = translate_srt_files(file_paths=[str(src)], config=cfg)
    batch = Path(summary["batch_directory"])
    delivered = batch / "es" / "in - ES.srt"
    review = json.loads((batch / "needs_review.json").read_text(encoding="utf-8"))
    return summary, delivered, review, calls


def _cue_text(delivered: Path, position: int) -> str:
    return parse_srt(delivered.read_text(encoding="utf-8"))[position].text


def test_invented_marker_is_kept_visible_and_flagged(tmp_path):
    targets = {5: "Intentamos", 6: "llegar a", 7: f"clientes de {M} __DNT_TERM_7__."}
    summary, delivered, review, calls = _run(tmp_path, SRC_567, targets)

    assert summary["failed_languages"] == []
    assert summary["successful_languages"][0]["status"] == "needs_review"
    assert len(calls) == 3  # first attempt + 2 recovery requests
    assert "__DNT_TERM_7__" in delivered.read_text(encoding="utf-8")
    assert _cue_text(delivered, 2) == "clientes de Acme __DNT_TERM_7__."

    reasons = {(i["cue_id"], i["reason"]) for i in review["items"]}
    assert reasons == {(7, "unknown_marker"), (7, "marker_left_in_output")}
    # "left as is" must be true of the delivered file
    for item in review["items"]:
        if "left as is" in item["detail"]:
            marker = item["detail"].split()[0]
            assert marker in delivered.read_text(encoding="utf-8")


def test_gapped_numbering_with_clean_replies_is_success(tmp_path):
    targets = {1: "Intentamos", 2: "llegar a", 4: f"clientes de {M}."}
    summary, delivered, review, calls = _run(tmp_path, SRC_124, targets)

    assert summary["failed_languages"] == []
    assert summary["successful_languages"][0]["status"] == "success"
    assert summary["needs_review_count"] == 0
    assert review["items"] == []
    assert len(calls) == 1
    assert _cue_text(delivered, 2) == "clientes de Acme."


def test_empty_cue_after_retries_is_written_and_flagged(tmp_path):
    targets = {1: "Intentamos", 2: "", 3: f"clientes de {M}."}
    summary, delivered, review, _calls = _run(tmp_path, SRC_123, targets)

    assert summary["failed_languages"] == []
    assert summary["successful_languages"][0]["status"] == "needs_review"
    assert delivered.exists()
    out = parse_srt(delivered.read_text(encoding="utf-8"))
    assert len(out) == len(parse_srt(SRC_123))
    assert [s.text for s in out] == ["Intentamos", "", "clientes de Acme."]
    assert {(i["cue_id"], i["reason"]) for i in review["items"]} == {(2, "empty_after_retries")}


@pytest.mark.parametrize(
    "garbled",
    ["＿＿DNT＿TERM＿０＿＿", "__DNT_TERM_０__", "__DNT​_TERM_0__"],
)
def test_garbled_marker_in_right_cue_is_restored(tmp_path, garbled):
    targets = {1: "Intentamos", 2: "llegar a", 3: f"clientes de {garbled}."}
    summary, delivered, review, calls = _run(tmp_path, SRC_123, targets)

    assert summary["failed_languages"] == []
    assert summary["successful_languages"][0]["status"] == "success"
    assert review["items"] == []
    assert len(calls) == 1
    assert _cue_text(delivered, 2) == "clientes de Acme."
