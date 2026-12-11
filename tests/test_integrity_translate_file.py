import json
import logging
from types import SimpleNamespace

import pytest

from srt_translator.core.config.language_config import LanguageConfig
from srt_translator.core.translator.evidence import EvidenceRecorder
from srt_translator.core.translator.integrity import FileOutcome, IntegrityFailure, ReplyError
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


def test_garbled_marker_in_right_cue_is_normalized_and_restored(tmp_path):
    garbled = "\uff3f\uff3fDNT\uff3fTERM\uff3f\uff10\uff3f\uff3f"  # full-width __DNT_TERM_0__
    outcome, out, calls = run_file(tmp_path, [reply("Intentamos", "llegar a", f"clientes de {garbled}.")])
    assert outcome.status == "clean" and outcome.review_items == []
    assert len(calls) == 1
    text = out.read_text(encoding="utf-8")
    assert "clientes de Acme." in text
    assert "DNT" not in text


def test_single_item_fallback_text_is_normalized(tmp_path):
    t = make_translator(dnt=("Acme",))
    t._evidence = EvidenceRecorder(tmp_path / "ev")
    # reply, malformed-JSON diagnostic probe, plain-string fallback
    t.client, calls = scripted_client(["not json", "probe answer", "clientes de __DNT_TERM_\uff10__"])
    items = t._translate_batch_json(src_items=[f"Acme customers {M}"], target_lang="es", termbase={}, batch_ids=[1])
    assert len(calls) == 3
    assert items == [{"id": 1, "tgt": f"clientes de {M}"}]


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


def test_unknown_marker_is_removed_and_flagged(tmp_path):
    bad = reply("Intentamos", "llegar a", f"clientes de {M} __DNT_TERM_7__.")
    outcome, out, _ = run_file(tmp_path, [bad, bad, bad])
    items = {(i.cue_id, i.reason): i for i in outcome.review_items}
    assert items[(3, "unknown_marker")].detail == "__DNT_TERM_7__ is not in the source; removed"
    written = out.read_text(encoding="utf-8")
    assert "__DNT_TERM_7__" not in written
    assert "clientes de Acme." in written and "Intentamos" in written and "llegar a" in written


def test_cue_left_empty_by_marker_removal_is_flagged_empty_after_retries(tmp_path):
    bad = reply("Intentamos", "__DNT_TERM_7__", f"clientes de {M}.")
    outcome, out, _ = run_file(tmp_path, [bad, bad, bad])
    reasons = {(i.cue_id, i.reason) for i in outcome.review_items}
    assert (2, "unknown_marker") in reasons and (2, "empty_after_retries") in reasons
    assert "__DNT_TERM_7__" not in out.read_text(encoding="utf-8")


def test_isolated_empty_cue_after_retries_is_written_and_flagged(tmp_path, monkeypatch):
    t_replies = [reply("Intentamos", "", f"clientes de {M}.")] * 2  # recovery replies are rejected (content)
    src = tmp_path / "in.srt"
    src.write_text(SRT3, encoding="utf-8")
    t = make_translator(dnt=("Acme",))
    t.client, calls = scripted_client(list(t_replies))
    monkeypatch.setattr(t, "_translate_batch_and_extract", lambda **_kw: ["Intentamos", "", f"clientes de {M}."])
    outcome = t.translate_file(
        input_filepath=str(src),
        output_filepath=str(tmp_path / "o.srt"),
        target_lang="es",
        evidence_dir=str(tmp_path / "ev"),
    )
    assert [(i.cue_id, i.reason) for i in outcome.review_items] == [(2, "empty_after_retries")]
    assert len(calls) == 2
    out = tmp_path / "o.srt"
    assert out.exists()
    text = out.read_text(encoding="utf-8")
    assert "Intentamos" in text and "clientes de Acme." in text


def test_mostly_empty_file_is_a_failure(tmp_path, monkeypatch):
    src = tmp_path / "in.srt"
    src.write_text(SRT3, encoding="utf-8")
    t = make_translator(dnt=("Acme",))
    t.client, _ = scripted_client([reply("", "", "")] * 2)
    monkeypatch.setattr(t, "_translate_batch_and_extract", lambda **_kw: ["", "", ""])
    with pytest.raises(IntegrityFailure):
        t.translate_file(
            input_filepath=str(src),
            output_filepath=str(tmp_path / "o.srt"),
            target_lang="es",
            evidence_dir=str(tmp_path / "ev"),
        )
    assert not (tmp_path / "o.srt").exists()


def test_strict_policy_fails_on_any_review_item(tmp_path):
    moved = reply("Intentamos", f"llegar a los clientes de {M}", "también.")
    with pytest.raises(IntegrityFailure):
        run_file(tmp_path, [moved, moved, moved], policy="STRICT")


def test_termbase_term_inside_a_protected_term_leaves_it_protected(tmp_path):
    srt = "1\n00:00:01,000 --> 00:00:02,000\nRead Understanding Variation today.\n"
    outcome, out, calls = run_file(
        tmp_path,
        [reply(f"Lee {M} hoy.")],
        dnt=("Understanding Variation",),
        termbase={"variation": "波动"},
        srt=srt,
    )
    assert outcome.status == "clean" and outcome.review_items == []
    assert len(calls) == 1
    assert "Lee Understanding Variation hoy." in out.read_text(encoding="utf-8")


def test_termbase_entry_identical_to_a_protected_term_keeps_the_name(tmp_path):
    # The termbase never rewrites the source, so a protected name stays protected.
    srt = "1\n00:00:01,000 --> 00:00:02,000\nUse ACME today.\n"
    outcome, out, _ = run_file(
        tmp_path,
        [reply(f"Usa {M} hoy.")],
        dnt=("ACME",),
        termbase={"ACME": "艾克米"},
        srt=srt,
    )
    assert outcome.status == "clean" and outcome.review_items == []
    assert "Usa ACME hoy." in out.read_text(encoding="utf-8")


def _flaky_client(steps: list):
    """Fake client: each step is a reply string or an exception instance to raise."""
    calls: list[dict] = []

    def create(**kwargs):
        calls.append(kwargs)
        step = steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=step))])

    return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create))), calls


def _run_flaky(tmp_path, steps):
    src = tmp_path / "in.srt"
    src.write_text(SRT3, encoding="utf-8")
    out = tmp_path / "out.srt"
    t = make_translator(dnt=("Acme",))
    t.client, calls = _flaky_client(steps)
    outcome = t.translate_file(
        input_filepath=str(src), output_filepath=str(out), target_lang="es", evidence_dir=str(tmp_path / "ev")
    )
    return outcome, out, calls


def _conn_error():
    import httpx
    from openai import APIConnectionError

    return APIConnectionError(request=httpx.Request("POST", "https://api.openai.com/v1/x"))


def test_transient_error_in_recovery_keeps_best_attempt_and_continues(tmp_path):
    moved = reply("Intentamos", f"llegar a los clientes de {M}", "también.")
    fixed = reply("Intentamos", "llegar a", f"clientes de {M}.")
    outcome, _, calls = _run_flaky(tmp_path, [moved, _conn_error(), fixed])
    assert outcome.status == "clean" and len(calls) == 3


def test_transient_errors_in_every_recovery_request_still_write_file(tmp_path):
    moved = reply("Intentamos", f"llegar a los clientes de {M}", "también.")
    outcome, out, calls = _run_flaky(tmp_path, [moved, _conn_error(), _conn_error()])
    assert len(calls) == 3
    assert outcome.status == "needs_review"
    assert {(i.cue_id, i.reason) for i in outcome.review_items} == {(3, "name_moved_out"), (2, "name_moved_in")}
    assert "llegar a los clientes de Acme" in out.read_text(encoding="utf-8")


def _status_error(cls, status: int, message: str):
    import httpx

    request = httpx.Request("POST", "https://api.openai.com/v1/x")
    return cls(message, response=httpx.Response(status, request=request), body=None)


def test_server_error_in_recovery_keeps_best_attempt_and_continues(tmp_path):
    from openai import InternalServerError

    moved = reply("Intentamos", f"llegar a los clientes de {M}", "también.")
    fixed = reply("Intentamos", "llegar a", f"clientes de {M}.")
    server_error = _status_error(InternalServerError, 500, "server error")
    outcome, _, calls = _run_flaky(tmp_path, [moved, server_error, fixed])
    assert outcome.status == "clean" and len(calls) == 3


def test_other_5xx_status_in_every_recovery_request_still_writes_file(tmp_path):
    from openai import APIStatusError

    moved = reply("Intentamos", f"llegar a los clientes de {M}", "también.")
    bad_gateway = _status_error(APIStatusError, 502, "bad gateway")
    outcome, out, calls = _run_flaky(tmp_path, [moved, bad_gateway, bad_gateway])
    assert len(calls) == 3 and outcome.status == "needs_review"
    assert "llegar a los clientes de Acme" in out.read_text(encoding="utf-8")


def test_client_status_error_in_recovery_is_raised(tmp_path):
    from openai import BadRequestError

    moved = reply("Intentamos", f"llegar a los clientes de {M}", "también.")
    with pytest.raises(BadRequestError):
        _run_flaky(tmp_path, [moved, _status_error(BadRequestError, 400, "bad request")])


def test_quota_error_in_recovery_is_raised(tmp_path):
    from openai import RateLimitError

    moved = reply("Intentamos", f"llegar a los clientes de {M}", "también.")
    quota = _status_error(RateLimitError, 429, "You exceeded your current quota (insufficient_quota)")
    with pytest.raises(RateLimitError):
        _run_flaky(tmp_path, [moved, quota])
