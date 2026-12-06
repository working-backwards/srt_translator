"""Re-read a saved translation and compare it with its source and with what was written."""

from __future__ import annotations

from pathlib import Path

from srt_translator.core.translator.integrity import PH_RE, ReviewItem
from srt_translator.core.translator.translator import _load_and_parse_file, parse_srt


def verify_saved_file(saved: Path, source: Path, written_text: str) -> tuple[bool, list[ReviewItem]]:
    """Return (structure_ok, review_items).

    structure_ok is False when cue numbers or timings differ from the source.
    Review items flag cues whose text changed after the translator wrote the file,
    and any marker left in the output.
    """
    src = _load_and_parse_file(str(source))
    out = parse_srt(saved.read_text(encoding="utf-8"))
    if len(out) != len(src) or any(
        (a.idx, a.start, a.end) != (b.idx, b.start, b.end) for a, b in zip(src, out, strict=True)
    ):
        return False, []
    written = {s.idx: s.text for s in parse_srt(written_text)}
    items: list[ReviewItem] = []
    for sub in out:
        if written.get(sub.idx) != sub.text:
            items.append(ReviewItem(sub.idx, "changed_after_write", (), None, "text changed after translation"))
        elif PH_RE.search(sub.text) or "__DNT" in sub.text:
            items.append(ReviewItem(sub.idx, "marker_left_in_output", (), None, "placeholder text in output"))
    return True, items
