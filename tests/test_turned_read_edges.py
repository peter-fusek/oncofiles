"""Edge cases of the turned read of rotated regions (#1267, the code of #1264).

Synthetic only: invented lines without values, a scripted ``read`` in place
of the vision model and no page image (``orientation.rotate_png`` is
replaced). The main paths are in ``tests/test_turned_read.py``; none of its
cases is repeated here.
"""

from __future__ import annotations

import difflib
import string

import pytest

from oncofiles.curated import ocr_markers, orientation, turned_read

REGION = ocr_markers.ROTATED_REGION
SPELLINGS = ("[ Rotated Region ]", "[ROTATED REGION]", "[rotated region ]", "[\tRotated region]")
PAGE = (
    "Záznam z kontroly\n"
    "Tlak a pulz v norme, bez ťažkostí.\n"
    "Lieky užíva pravidelne, vedľajšie účinky neudáva.\n"
    "Ďalšia kontrola o šesť týždňov."
)
NOTE = "Dopísané na okraji: vziať so sebou zoznam liekov"
SEAL = "Poliklinika Vzorová, oddelenie rehabilitácie, dvere dvanásť"
EXTRA = "Objednať sa telefonicky vopred"
LABEL = "Okraj B"  # a short line: below SAME_LINE_MIN_CHARS once folded
# a block as ``read_turned`` builds it, with brackets and backslashes inside
BLOCK = f"{turned_read.OPEN}\nhodnota [?] [x] \\1 \\g<0>\n{turned_read.CLOSE}"
QUARTER, THREE_QUARTERS = turned_read.SIDEWAYS  # clockwise turns of the page image
HALF = turned_read.UPSIDE_DOWN
SIDEWAYS = list(turned_read.SIDEWAYS)
ALL_TURNS = [*SIDEWAYS, HALF]  # the order the turns are asked in
MIN = turned_read.SAME_LINE_MIN_CHARS
FENCE = turned_read.FENCE_MIN_UPRIGHT_CHARS


class ReaderDownError(RuntimeError):
    """The scripted transcription call failed."""


def _known(*lines: str) -> list[str]:
    """The upright page's lines as ``read_turned`` hands them to ``new_lines``."""
    return [turned_read._fold(line) for line in lines]


def _reader(monkeypatch, by_angle: dict[int, str], *, fail_at: int | None = None):
    """``read`` for ``read_turned``: the answer scripted per turn (a bare
    marker for any other turn); the list of the turns asked comes back too."""
    asked: list[int] = []
    monkeypatch.setattr(orientation, "rotate_png", lambda png, deg: b"turn:%d" % deg)

    def read(image: bytes) -> str:
        angle = int(image.split(b":")[1])
        asked.append(angle)
        if angle == fail_at:
            raise ReaderDownError("scripted failure")
        return by_angle.get(angle, REGION)

    return read, asked


# ── the markers ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("marker", SPELLINGS)
def test_a_spaced_or_upper_case_marker_is_a_marker(marker):
    text = f"{PAGE}\n{marker}\nkoniec strany"
    assert ocr_markers.has_rotated_region(text)
    assert ocr_markers.count_rotated_regions(text) == 1
    assert ocr_markers.strip_rotation_markers(text) == f"{PAGE}\n\nkoniec strany"
    assert ocr_markers.replace_rotated_regions(text, BLOCK) == f"{PAGE}\n{BLOCK}\nkoniec strany"


def test_every_spelling_counts_and_only_the_first_one_gets_the_block():
    gap = "\n--\n"
    text = gap.join(SPELLINGS)
    rest = gap * (len(SPELLINGS) - 1)
    assert ocr_markers.count_rotated_regions(text) == len(SPELLINGS)
    assert ocr_markers.strip_rotation_markers(text) == rest
    replaced = ocr_markers.replace_rotated_regions(text, BLOCK)
    assert replaced == BLOCK + rest and replaced.count(BLOCK) == 1


@pytest.mark.parametrize(
    "text",
    [
        PAGE,
        "",
        "the words rotated region without brackets, [rotated] and [region] apart",
        f"[chart: os x [?] popis y]\n{BLOCK}\n[handwritten] [?]",  # other markers' brackets
    ],
)
def test_a_text_without_a_marker_comes_back_unchanged(text):
    assert not ocr_markers.has_rotated_region(text)
    assert ocr_markers.count_rotated_regions(text) == 0
    assert ocr_markers.strip_rotation_markers(text) == text
    assert ocr_markers.replace_rotated_regions(text, BLOCK) == text


def test_no_text_is_an_empty_text():
    assert ocr_markers.count_rotated_regions(None) == 0
    assert ocr_markers.strip_rotation_markers(None) == ""
    assert ocr_markers.replace_rotated_regions(None, BLOCK) == ""


def test_a_block_with_brackets_is_put_in_as_it_is():
    # the block is text, never a pattern: brackets, ``[?]`` and backslashes stay
    text = f"{PAGE}\n{REGION}\nkoniec strany [?]"
    replaced = ocr_markers.replace_rotated_regions(text, BLOCK)
    assert replaced == f"{PAGE}\n{BLOCK}\nkoniec strany [?]"
    assert ocr_markers.count_rotated_regions(replaced) == 0
    assert ocr_markers.strip_rotation_markers(replaced) == replaced  # the block's own brackets stay


def test_a_stamp_marker_is_stripped_but_is_no_region():
    text = f"{PAGE}\n[ Rotated Stamp ]"
    assert ocr_markers.count_rotated_regions(text) == 0
    assert ocr_markers.replace_rotated_regions(text, BLOCK) == text
    assert ocr_markers.strip_rotation_markers(text) == f"{PAGE}\n"


# ── which lines of a turned reading are new ──────────────────────────────


def test_crlf_line_ends_are_line_ends():
    windows = f"[handwritten]\n{PAGE}\n{NOTE}\n\n{EXTRA}\n".replace("\n", "\r\n")
    assert turned_read.new_lines(windows, _known(*PAGE.splitlines())) == [NOTE, EXTRA]


def test_a_reading_with_crlf_on_both_sides_adds_only_the_new_line(monkeypatch):
    answer = f"{PAGE}\n{REGION}".replace("\n", "\r\n")
    turned = f"{REGION}\n{PAGE}\n{NOTE}\n".replace("\n", "\r\n")
    read, _ = _reader(monkeypatch, {QUARTER: turned})
    out = turned_read.read_turned(b"page", answer, read)
    block = out.text.split(turned_read.OPEN)[1].split(turned_read.CLOSE)[0]
    assert out.read and block == f"\n{NOTE}\n"  # no carriage return, nothing of the page's own


@pytest.mark.parametrize(
    "again",
    ["OKRAJ B", "okraj [?] b", "Okraj: B.", "  okraj - b  ", "[?] Okraj, B [?]"],
)
def test_a_line_differing_by_case_punctuation_or_the_uncertain_mark_is_known(again):
    # short on purpose: below SAME_LINE_MIN_CHARS only the exact folded line
    # counts, so it is the folding that makes these one line, not the ratio
    assert len(turned_read._fold(LABEL)) < MIN
    assert turned_read.new_lines(again, _known(LABEL)) == []
    assert turned_read.new_lines(f"{again}\n{NOTE}", _known(LABEL)) == [NOTE]


def test_a_long_line_read_in_capitals_with_a_doubt_is_known_too():
    shouted = "\n".join(f"{line.upper()} [?]" for line in PAGE.splitlines())
    assert turned_read.new_lines(shouted, _known(*PAGE.splitlines())) == []


def _letters(length: int, last: str) -> str:
    """A line of ``length`` letters that ends with ``last`` (already folded)."""
    return string.ascii_lowercase[: length - 1] + last


def test_a_line_below_the_minimum_length_is_compared_exactly_only():
    long_a, long_b = _letters(MIN, "x"), _letters(MIN, "z")
    short_a, short_b = _letters(MIN - 1, "x"), _letters(MIN - 1, "z")
    for a, b in ((long_a, long_b), (short_a, short_b)):  # by the ratio each pair is one line
        assert difflib.SequenceMatcher(None, a, b).ratio() >= turned_read.SAME_LINE_RATIO
    assert turned_read.new_lines(long_a, [long_b]) == []  # at the minimum: close enough is known
    assert turned_read.new_lines(short_a, [short_b]) == [short_a]  # one letter fewer: it is new
    assert turned_read.new_lines(short_a, [short_a]) == []  # the very same short line is known
    # a short line on either side is never matched by closeness
    assert turned_read.new_lines(short_a, [long_b]) == [short_a]
    assert turned_read.new_lines(long_a, [short_b]) == [long_a]


def test_the_same_new_line_twice_is_kept_once_in_reading_order():
    slip = NOTE.replace("zoznam", "zoznan")  # read once more with one letter wrong
    turned = "\n".join(
        [EXTRA, NOTE, NOTE, NOTE.upper(), f"{NOTE} [?]", slip, LABEL, LABEL, EXTRA, SEAL]
    )
    assert turned_read.new_lines(turned, []) == [EXTRA, NOTE, LABEL, SEAL]


# ── read_turned ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "answer",
    [PAGE, "", f"{PAGE}\n[rotated stamp]\n[chart: os x, popis y]\n{BLOCK}"],
)
def test_an_answer_without_a_marker_makes_no_call(monkeypatch, answer):
    turned: list[int] = []
    monkeypatch.setattr(orientation, "rotate_png", lambda png, deg: turned.append(deg))

    def read(image: bytes) -> str:
        raise AssertionError("no transcription call expected")

    out = turned_read.read_turned(b"page", answer, read)
    assert (out.text, out.read, out.calls, out.angles) == (answer, False, 0, [])
    assert turned == []  # the page image is not even turned


@pytest.mark.parametrize("failing", ALL_TURNS)
def test_an_error_of_the_reader_is_not_swallowed(monkeypatch, failing):
    read, asked = _reader(monkeypatch, {}, fail_at=failing)
    with pytest.raises(ReaderDownError):
        turned_read.read_turned(b"page", f"{PAGE}\n{REGION}", read)
    assert asked == ALL_TURNS[: ALL_TURNS.index(failing) + 1]  # and nothing is read after it


def test_an_error_after_a_good_reading_is_not_swallowed_either(monkeypatch):
    read, asked = _reader(monkeypatch, {QUARTER: f"{REGION}\n{NOTE}"}, fail_at=THREE_QUARTERS)
    with pytest.raises(ReaderDownError):
        turned_read.read_turned(b"page", f"{PAGE}\n{REGION}", read)
    assert asked == SIDEWAYS


ONE_MARKER = f"{PAGE}\n{REGION}"
TWO_MARKERS = f"{REGION}\n{PAGE}\n{REGION}"
FOUND = f"{REGION}\n{NOTE}"
PAIR, ALL = len(SIDEWAYS), len(ALL_TURNS)  # calls: the sideways turns; those and upside down
# name: (the upright answer, the reading per turn, transcription calls, blocks added)
SCENARIOS = {
    "no marker": (PAGE, {QUARTER: FOUND}, 0, 0),
    "one marker, read at the first sideways turn": (ONE_MARKER, {QUARTER: FOUND}, PAIR, 1),
    "one marker, read at the second sideways turn": (ONE_MARKER, {THREE_QUARTERS: FOUND}, PAIR, 1),
    "one marker, read upside down": (ONE_MARKER, {HALF: FOUND}, ALL, 1),
    "one marker, nothing readable": (ONE_MARKER, {}, ALL, 0),
    "one marker, both sideways turns add text": (
        ONE_MARKER,
        {QUARTER: FOUND, THREE_QUARTERS: f"{REGION}\n{SEAL}"},
        PAIR,
        1,
    ),
    "one marker, both sideways turns add the same text": (
        ONE_MARKER,
        {QUARTER: FOUND, THREE_QUARTERS: FOUND},
        PAIR,
        1,
    ),
    "two markers, read sideways only": (TWO_MARKERS, {THREE_QUARTERS: FOUND}, ALL, 1),
    "two markers, read upside down only": (TWO_MARKERS, {HALF: FOUND}, ALL, 1),
    "two markers, nothing readable": (TWO_MARKERS, {}, ALL, 0),
    "two markers, the upside-down turn repeats the sideways text": (
        TWO_MARKERS,
        {QUARTER: FOUND, HALF: f"{REGION}\n{NOTE.upper()} [?]"},
        ALL,
        1,
    ),
    "spaced and upper-case markers on both sides": (
        f"[ Rotated Region ]\n{PAGE}\n[ROTATED REGION]",
        {THREE_QUARTERS: f"[ ROTATED REGION ]\n{NOTE}", HALF: f"[Rotated Region]\n{SEAL}"},
        ALL,
        2,
    ),
    "three markers, every turn adds text": (
        f"{REGION}\n{PAGE}\n{REGION}\n{REGION}",
        {
            QUARTER: FOUND,
            THREE_QUARTERS: f"{REGION}\n{SEAL}\n{EXTRA}",
            HALF: f"{REGION}\n{EXTRA}\nIné: {NOTE}",
        },
        ALL,
        2,
    ),
}


@pytest.mark.parametrize(
    ("answer", "by_angle", "calls", "blocks"), SCENARIOS.values(), ids=list(SCENARIOS)
)
def test_calls_and_blocks_add_up_in_every_scenario(monkeypatch, answer, by_angle, calls, blocks):
    read, asked = _reader(monkeypatch, by_angle)
    out = turned_read.read_turned(b"page", answer, read)
    assert out.calls == len(asked) == calls
    assert asked == ALL_TURNS[:calls]
    assert out.read is bool(blocks)
    assert len(out.angles) == blocks and set(out.angles) <= set(by_angle)
    if not out.read:
        assert out.text == answer  # nothing accepted: the page text is untouched
        return
    assert not ocr_markers.has_rotated_region(out.text)  # in any spelling
    before, *opened = out.text.split(turned_read.OPEN)
    assert len(opened) == blocks and turned_read.CLOSE not in before
    assert all(part.count(turned_read.CLOSE) == 1 for part in opened)  # one close per open
    assert all(line in out.text for line in PAGE.splitlines())  # the page's own text stays


# ── the fence guard, at its threshold ────────────────────────────────────


def _upright(chars: int) -> str:
    """Page text of its own with exactly ``chars`` letters and digits; the
    commas, spaces, underscore and full stop around them do not count."""
    stream = ("kontrola7" * chars)[:chars]
    word = len("slovo")  # letters and digits per word
    text = ", ".join(stream[at : at + word] for at in range(0, chars, word)) + "_."
    assert sum(ch.isalnum() for ch in text) == chars
    return text


@pytest.mark.parametrize(
    ("chars", "fenced", "trusted"),
    [
        (FENCE, False, False),  # at the threshold a reading that fences nothing is not trusted
        (FENCE, True, True),  # its own marker makes the same reading count
        (FENCE - 1, False, True),  # one letter fewer: no fence is asked for
        (FENCE - 1, True, True),
    ],
)
def test_the_fence_is_needed_from_exactly_the_threshold(monkeypatch, chars, fenced, trusted):
    reading = f"{REGION}\n{NOTE}" if fenced else NOTE
    read, asked = _reader(monkeypatch, dict.fromkeys(ALL_TURNS, reading))
    answer = f"{_upright(chars)}\n{REGION}"
    out = turned_read.read_turned(b"page", answer, read)
    assert out.read is trusted and out.calls == len(asked)
    if trusted:
        assert asked == SIDEWAYS and f"{turned_read.OPEN}\n{NOTE}\n{turned_read.CLOSE}" in out.text
    else:
        assert asked == ALL_TURNS and out.text == answer  # every turn tried, none trusted


def test_only_the_pages_own_text_counts_towards_the_fence(monkeypatch):
    # the handwriting line, a chart block and a stamp marker are not text of its own
    answer = (
        f"[handwritten]\n{_upright(FENCE - 1)}\n[chart: os x, popis y]\n[rotated stamp]\n{REGION}"
    )
    read, _ = _reader(monkeypatch, dict.fromkeys(ALL_TURNS, NOTE))
    assert turned_read.read_turned(b"page", answer, read).read
    one_more = answer.replace(REGION, f"k\n{REGION}")  # one more letter of its own
    read, _ = _reader(monkeypatch, dict.fromkeys(ALL_TURNS, NOTE))
    assert not turned_read.read_turned(b"page", one_more, read).read
