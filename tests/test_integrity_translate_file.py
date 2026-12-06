import json
import logging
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
