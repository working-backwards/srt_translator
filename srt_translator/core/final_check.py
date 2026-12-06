"""Re-read a saved translation and compare it with its source and with what was written."""

from __future__ import annotations

from pathlib import Path

from srt_translator.core.translator.integrity import LOOSE_PH_RE, PH_RE, ReviewItem
from srt_translator.core.translator.translator import _load_and_parse_file, parse_srt


def verify_saved_file(saved: Path, source: Path, written_text: str) -> tuple[bool, list[ReviewItem]]:
    """Return (structure_ok, review_items).

    Cues are compared by position, not by number: the translator always renumbers
    its output 1..N, while a source may be numbered 1,2,4 or 5,6,7.
    structure_ok is False when the cue count or any cue's timing differs from the source.
    Review items flag cues whose text changed after the translator wrote the file,
    and any marker left in the output, including garbled (Unicode) variants. They name the source cue number.
    """
    src = _load_and_parse_file(str(source))
    out = parse_srt(saved.read_text(encoding="utf-8"))
    if len(out) != len(src) or any((a.start, a.end) != (b.start, b.end) for a, b in zip(src, out, strict=True)):
        return False, []
    written = [s.text for s in parse_srt(written_text)]
    items: list[ReviewItem] = []
    for pos, (src_sub, sub) in enumerate(zip(src, out, strict=True)):
        cue_id = src_sub.idx
        if pos >= len(written) or written[pos] != sub.text:
            items.append(ReviewItem(cue_id, "changed_after_write", (), None, "text changed after translation"))
        elif PH_RE.search(sub.text) or LOOSE_PH_RE.search(sub.text) or "__DNT" in sub.text:
            items.append(ReviewItem(cue_id, "marker_left_in_output", (), None, "placeholder text in output"))
    return True, items
