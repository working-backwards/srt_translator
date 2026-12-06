import json

import pytest

from srt_translator.core.translator.integrity import (
    MarkerFinding,
    ReplyError,
    ReviewItem,
    batch_score,
    check_markers,
    content_problem,
    describe_findings,
    normalize_markers,
    parse_reply,
    preprocessing_conflicts,
    remove_unsupported,
    restore_supported,
)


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


M0, M1 = "__DNT_TERM_0__", "__DNT_TERM_1__"


def test_check_markers_clean_batch_has_no_findings():
    assert check_markers([f"a {M0}", "b"], [f"x {M0}", "y"]) == []


def test_check_markers_reports_move_to_a_neighbour():
    findings = check_markers(["a", f"b {M0}"], [f"x {M0}", "y"])
    assert findings == [MarkerFinding("moved", "0", 1, 0)]


def test_check_markers_reports_move_two_cues_away():
    findings = check_markers(["a", "b", f"c {M0}"], [f"x {M0}", "y", "z"])
    assert findings == [MarkerFinding("moved", "0", 2, 0)]


def test_check_markers_counts_repeated_occurrences():
    # One of two copies lost: a set comparison would miss this.
    findings = check_markers([f"{M0} and {M0}"], [f"x {M0}"])
    assert findings == [MarkerFinding("missing", "0", 0, None)]


def test_check_markers_reports_extra_and_unknown():
    findings = check_markers([f"a {M0}"], [f"x {M0} {M0} __DNT_TERM_7__"])
    assert MarkerFinding("extra", "0", None, 0) in findings
    assert MarkerFinding("unknown", "7", None, 0) in findings


def test_missing_in_one_cue_balanced_by_extra_in_another_is_not_clean():
    findings = check_markers([f"a {M0}", f"b {M1}"], ["x", f"y {M1} {M0}"])
    assert findings  # reported as a move: never clean


def test_batch_score_orders_hard_findings_before_moves():
    src = ["a", f"b {M0}"]
    moved = [f"x {M0}", "y"]
    lost = ["x", "y"]
    assert batch_score(src, moved, check_markers(src, moved)) == (0, 1)
    assert batch_score(src, lost, check_markers(src, lost)) == (1, 0)
    assert batch_score(src, ["x", ""], check_markers(src, ["x", ""])) == (2, 0)  # missing + empty


def test_restore_supported_restores_only_source_supported_markers():
    text = f"{M0} y __DNT_TERM_5__ z __DNT_TERM_9__"
    out = restore_supported(text, {"0"}, {"0": "Acme", "5": "Zeta"})
    assert out == "Acme y __DNT_TERM_5__ z __DNT_TERM_9__"


def test_preprocessing_conflicts_detects_a_term_consumed_by_the_termbase():
    assert preprocessing_conflicts(f"the book {M0}", "the book Understanding 波动") == ["0"]
    assert preprocessing_conflicts(f"a {M0}", f"a {M0}") == []


def test_describe_findings_names_items_by_request_id():
    note = describe_findings([MarkerFinding("moved", "0", 1, 0)], [41, 42], [])
    assert "__DNT_TERM_0__ belongs in item 42 but was placed in item 41" in note
    assert "item 43" not in note
    assert "was empty" in describe_findings([], [41, 42], [1])


def test_review_item_to_dict():
    item = ReviewItem(42, "name_moved_in", (41,), "ev.json", "Acme belongs to cue 41")
    assert item.to_dict(file="es/a - ES.srt", language="es") == {
        "file": "es/a - ES.srt",
        "language": "es",
        "cue_id": 42,
        "reason": "name_moved_in",
        "neighbours": [41],
        "evidence": "ev.json",
        "detail": "Acme belongs to cue 41",
    }


FW_US = "\uff3f"  # full-width low line
ZWSP = "\u200b"


@pytest.mark.parametrize(
    "garbled",
    [
        f"{FW_US}{FW_US}DNT{FW_US}TERM{FW_US}3{FW_US}{FW_US}",  # full-width underscores
        "__DNT_TERM_\uff13__",  # full-width digit
        f"__DNT{ZWSP}_TERM_3__",  # zero-width space at the join
        "__DNTTERM_3__",  # dropped join underscore
        f"__DNT_TERM{FW_US}\uff13{FW_US}_",  # mixed
    ],
)
def test_normalize_markers_makes_garbled_forms_canonical(garbled):
    assert normalize_markers(f"Hola {garbled}, adiós.") == "Hola __DNT_TERM_3__, adiós."


def test_normalize_markers_handles_multi_digit_full_width_index():
    assert normalize_markers("__DNT_TERM_\uff11\uff12__") == "__DNT_TERM_12__"


def test_normalize_markers_leaves_canonical_markers_unchanged():
    text = "clientes de __DNT_TERM_0__ y __DNT_TERM_12__."
    assert normalize_markers(text) == text


@pytest.mark.parametrize(
    "text",
    ["", "Plain text.", "我们努力接触客户。", "TERM_3 and DNT TERM 3", "The TERMINAL is open.", "__TERM_3__"],
)
def test_normalize_markers_leaves_ordinary_text_unchanged(text):
    assert normalize_markers(text) == text


def test_remove_unsupported_drops_out_of_range_marker_and_tidies_spacing():
    assert remove_unsupported("Hello __DNT_TERM_7__ world.", {"0"}) == "Hello world."
    assert remove_unsupported("Hello world __DNT_TERM_7__.", {"0"}) == "Hello world."
    assert remove_unsupported("__DNT_TERM_7__ Hello there", {"0"}) == "Hello there"


def test_remove_unsupported_handles_chinese_text():
    assert remove_unsupported("我们 __DNT_TERM_7__ 的客户。", {"0"}) == "我们 的客户。"
    assert remove_unsupported("客户 __DNT_TERM_7__。", {"0"}) == "客户。"


def test_remove_unsupported_keeps_supported_markers():
    text = "A __DNT_TERM_0__ and __DNT_TERM_7__ end."
    assert remove_unsupported(text, {"0"}) == "A __DNT_TERM_0__ and end."
    assert remove_unsupported("A __DNT_TERM_0__ end.", {"0"}) == "A __DNT_TERM_0__ end."


def test_remove_unsupported_returns_text_without_removals_unchanged():
    assert remove_unsupported("No  markers   here .", set()) == "No  markers   here ."
    assert remove_unsupported("  Keep  __DNT_TERM_0__  spaces ", {"0"}) == "  Keep  __DNT_TERM_0__  spaces "
    assert remove_unsupported("", {"0"}) == ""


def test_remove_unsupported_cue_with_only_an_invented_marker_becomes_empty():
    assert remove_unsupported("__DNT_TERM_7__", set()) == ""


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Wait ... what __DNT_TERM_7__", "Wait ... what"),
        ("Quoi __DNT_TERM_7__ ?", "Quoi ?"),
        ("clientes de Acme __DNT_TERM_7__.", "clientes de Acme."),
        ("line one __DNT_TERM_7__\nline two", "line one\nline two"),
        ("a\n__DNT_TERM_7__ b", "a\nb"),
        ("foo__DNT_TERM_7__bar", "foo bar"),
        ("说__DNT_TERM_7__。", "说。"),
        ("foo__DNT_TERM_7__ bar", "foo bar"),
        ("a __DNT_TERM_7__ __DNT_TERM_8__ b", "a b"),
    ],
)
def test_remove_unsupported_tidies_only_at_the_removal_point(text, expected):
    assert remove_unsupported(text, {"0"}) == expected


def test_remove_unsupported_preserves_odd_spacing_elsewhere():
    text = "Hi  there ,  ok ...  and __DNT_TERM_7__ more !  Done"
    assert remove_unsupported(text, {"0"}) == "Hi  there ,  ok ...  and more !  Done"
