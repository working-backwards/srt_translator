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
