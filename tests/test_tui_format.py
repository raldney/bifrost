"""Pure helpers of the TUI screens: age, cell width and clipping, filter, held phase, severity
counts, the phase detail text and the status cells. No Textual is started here."""

import time

import pytest

from bifrost import overview
from bifrost.tui import format as fmt
from bifrost.tui import themes


def _item(
    phase_id: str, *, title: str = "title", lane: str | None = None, status: str = "OPEN",
    agent: str | None = None,
) -> overview.QueueItem:  # fmt: skip
    return overview.QueueItem(
        id=phase_id,
        title=title,
        priority=2,
        lane=lane,
        status=status,
        agent=agent,
        branch=f"feat/{phase_id}",
    )


# ── age ───────────────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (-5, "0s"),
        (0, "0s"),
        (12, "12s"),
        (59.9, "59s"),
        (60, "1m"),
        (240, "4m"),
        (3599, "59m"),
        (3600, "1h"),
        (86399, "23h"),
        (86400, "1d"),
        (3 * 86400 + 5, "3d"),
    ],
)
def test_humanize_age_steps_at_each_unit_boundary(seconds: float, expected: str) -> None:
    assert fmt.humanize_age(seconds) == expected


# ── cell width and clipping ───────────────────────────────────────────────────────────────────


def test_cell_width_counts_wide_glyphs_double_and_marks_zero() -> None:
    assert fmt.cell_width("abc") == 3
    assert fmt.cell_width("日本") == 4
    assert fmt.cell_width("é") == 1


def test_clip_leaves_a_value_that_fits_untouched() -> None:
    assert fmt.clip("abcde", 5, ascii_only=False) == "abcde"
    assert fmt.clip("日本語", 6, ascii_only=False) == "日本語"


def test_clip_adds_an_ellipsis_within_the_width() -> None:
    assert fmt.clip("abcdef", 5, ascii_only=False) == "abcd…"
    assert fmt.cell_width(fmt.clip("abcdef", 5, ascii_only=False)) == 5


def test_clip_in_ascii_uses_three_dots() -> None:
    assert fmt.clip("abcdef", 5, ascii_only=True) == "ab..."


def test_clip_never_splits_a_wide_glyph() -> None:
    clipped = fmt.clip("日本語テキスト", 6, ascii_only=False)

    assert clipped == "日本…"
    assert fmt.cell_width(clipped) == 5


def test_clip_narrower_than_the_marker_cuts_without_it() -> None:
    assert fmt.clip("abcdef", 2, ascii_only=True) == "ab"


# ── queue filter ──────────────────────────────────────────────────────────────────────────────


def test_filter_matches_id_title_or_lane_case_insensitively() -> None:
    items = [
        _item("p-031", title="auth: refresh token", lane="api"),
        _item("p-032", title="queue: lease renew", lane="core"),
        _item("p-033", title="docs: quickstart", lane=None),
    ]

    assert [i.id for i in fmt.filter_queue(items, "P-032")] == ["p-032"]
    assert [i.id for i in fmt.filter_queue(items, "REFRESH")] == ["p-031"]
    assert [i.id for i in fmt.filter_queue(items, "core")] == ["p-032"]


def test_blank_filter_keeps_everything_in_order() -> None:
    items = [_item("p-2"), _item("p-1")]

    assert [i.id for i in fmt.filter_queue(items, "  ")] == ["p-2", "p-1"]


def test_filter_without_a_match_is_empty() -> None:
    assert fmt.filter_queue([_item("p-1", title="x")], "zzz") == []


# ── held phase ────────────────────────────────────────────────────────────────────────────────


def test_held_phase_is_the_active_phase_claimed_by_the_agent() -> None:
    items = [
        _item("p-1", status="IN_PROGRESS", agent="codex-1"),
        _item("p-2", status="MERGED", agent="codex-1"),
        _item("p-3", status="IN_REVIEW", agent="gemini-1"),
    ]

    assert fmt.held_phase("codex-1", items) == "p-1"
    assert fmt.held_phase("gemini-1", items) == "p-3"


@pytest.mark.parametrize("status", ["OPEN", "ABANDONED", "MERGED", "DROPPED"])
def test_a_phase_that_is_not_active_is_not_held(status: str) -> None:
    assert fmt.held_phase("codex-1", [_item("p-1", status=status, agent="codex-1")]) is None


def test_no_phase_for_an_agent_gives_none() -> None:
    assert fmt.held_phase("codex-1", [_item("p-1", status="IN_PROGRESS")]) is None


# ── severity counts ───────────────────────────────────────────────────────────────────────────


def test_count_findings_is_zero_filled_for_every_severity() -> None:
    findings = [
        overview.Finding(severity="MAJOR", where="a:1", problem="x"),
        overview.Finding(severity="MAJOR", where="b:2", problem="y"),
    ]

    assert fmt.count_findings(findings) == {"BLOCKER": 0, "MAJOR": 2, "MINOR": 0}
    assert fmt.count_findings([]) == {"BLOCKER": 0, "MAJOR": 0, "MINOR": 0}


# ── clock ─────────────────────────────────────────────────────────────────────────────────────


def test_clock_shows_local_hours_minutes_seconds() -> None:
    stamp = 1_700_000_000.0

    assert fmt.clock(stamp) == time.strftime("%H:%M:%S", time.localtime(stamp))


# ── phase detail text ─────────────────────────────────────────────────────────────────────────


def _detail(last: overview.LastReview | None = None) -> overview.PhaseDetail:
    return overview.PhaseDetail(
        id="p-031", title="auth: refresh token", status="IN_REVIEW", lane="api",
        branch="feat/auth", base_branch="main", touches=("a.py", "b.py"), blocked_by=(),
        agent="gemini-1", priority=2, critical=False, instructions="Rotate the token.",
        last_review=last,
    )  # fmt: skip


def test_detail_text_has_the_card_with_a_word_next_to_the_glyph() -> None:
    text = fmt.detail_text(_detail(), ascii_only=False)

    assert "auth: refresh token" in text
    assert "status: ◐ in review" in text
    assert "lane: api" in text
    assert "touches: a.py, b.py" in text
    assert "blocked by: none" in text
    assert "agent: gemini-1" in text
    assert "Rotate the token." in text
    assert "last review: none" in text


def test_detail_text_in_ascii_uses_the_ascii_glyph() -> None:
    text = fmt.detail_text(_detail(), ascii_only=True)

    assert "status: ~ in review" in text
    assert "◐" not in text


def test_detail_text_lists_the_last_review_with_its_findings() -> None:
    last = overview.LastReview(
        review=41,
        verdict="changes_requested",
        implemented_by="codex-1",
        summary="cut the cache",
        findings=(overview.Finding(severity="BLOCKER", where="a.py:3", problem="leaks"),),
    )

    text = fmt.detail_text(_detail(last), ascii_only=False)

    assert "last review: #41 by codex-1" in text
    assert "verdict: changes_requested" in text
    assert "summary: cut the cache" in text
    assert "findings: BLOCKER 1 · MAJOR 0 · MINOR 0" in text
    assert "BLOCKER a.py:3 leaks" in text


def test_detail_text_shows_a_review_without_a_verdict_as_waiting() -> None:
    last = overview.LastReview(
        review=7, verdict=None, implemented_by="codex-1", summary="s", findings=()
    )

    assert "verdict: waiting" in fmt.detail_text(_detail(last), ascii_only=False)


def test_status_key_maps_every_phase_status_and_refuses_unknown() -> None:
    assert themes.phase_status_key("IN_REVIEW") == "in_review"
    assert themes.phase_status_key("DROPPED") == "dropped"
    with pytest.raises(KeyError):
        themes.phase_status_key("LOST")


# ── status cells and the new labels ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "wide", "ascii_only", "expected"),
    [
        ("ready", True, False, "○ ready"),
        ("in_review", True, False, "◐ in review"),
        ("changes_requested", True, False, "↺ changes requested"),
        ("approved", True, False, "◆ approved"),
        ("abandoned", True, False, "⊘ abandoned"),
        ("merged", True, False, "✓ merged"),
        ("working", False, False, "●"),
        ("in_review", True, True, "~ in review"),
        ("changes_requested", False, True, "<"),
        ("dropped", False, True, "."),
    ],
)
def test_status_cell_is_glyph_and_word_when_wide_and_glyph_alone_when_narrow(
    status: str, wide: bool, ascii_only: bool, expected: str
) -> None:
    assert themes.status_cell(status, wide=wide, ascii_only=ascii_only) == expected


def test_every_status_key_has_an_ascii_glyph_with_no_unicode() -> None:
    keys = {themes.phase_status_key(s) for s in fmt_phase_statuses()}
    for key in keys:
        assert themes.status_cell(key, wide=True, ascii_only=True).isascii()


def test_new_labels_follow_the_theme() -> None:
    assert themes.label(themes.NORDIC, "waiting") == "Thing · waiting"
    assert themes.label(themes.NORDIC, "verdicts") == "Thing · verdicts"
    assert themes.label(themes.NORDIC, "detail") == "Norns · phase"
    assert themes.label(themes.NEUTRAL, "waiting") == "Waiting"
    assert themes.label(themes.NEUTRAL, "verdicts") == "Verdicts"
    assert themes.label(themes.NEUTRAL, "detail") == "Phase"


def fmt_phase_statuses() -> list[str]:
    return [
        "OPEN", "IN_PROGRESS", "IN_REVIEW", "CHANGES_REQUESTED", "APPROVED", "BLOCKED",
        "ABANDONED", "MERGED", "DROPPED",
    ]  # fmt: skip


def _event(event_id: int, kind: str, ts: float) -> overview.Event:
    return overview.Event(id=event_id, ts=ts, kind=kind, agent="claude-1", ref="p-001", data={})


def test_strip_shows_the_two_newest_events_newest_first():
    events = [_event(1, "phase_started", 1.0), _event(2, "review_claimed", 2.0),
              _event(3, "review_decided", 3.0)]  # fmt: skip
    lines = fmt.strip_lines(events, width=80, ascii_only=False)
    assert len(lines) == 2
    assert lines[0].startswith(fmt.clock(3.0))
    assert "review_decided" in lines[0]
    assert "review_claimed" in lines[1]


def test_strip_lines_are_clipped_to_the_width():
    lines = fmt.strip_lines([_event(1, "review_decided", 1.0)], width=12, ascii_only=True)
    assert all(fmt.cell_width(line) <= 12 for line in lines)


def test_strip_of_no_events_is_empty():
    assert fmt.strip_lines([], width=80, ascii_only=False) == []


@pytest.mark.parametrize(
    ("verdict", "wide", "ascii_only", "expected"),
    [
        ("approved", True, False, "◆ approved"),
        ("approved", True, True, "^ approved"),
        ("approved", False, False, "◆"),
        ("changes_requested", True, False, "↺ changes requested"),
    ],
)
def test_a_current_verdict_has_no_superseded_mark(
    verdict: str, wide: bool, ascii_only: bool, expected: str
) -> None:
    assert (
        themes.verdict_cell(verdict, superseded=False, wide=wide, ascii_only=ascii_only) == expected
    )


@pytest.mark.parametrize(
    ("verdict", "wide", "ascii_only", "expected"),
    [
        ("approved", True, False, "◆ approved (superseded)"),
        ("changes_requested", True, True, "< changes requested (superseded)"),
        ("approved", False, False, "◆ (old)"),
        ("approved", False, True, "^ (old)"),
    ],
)
def test_a_superseded_verdict_keeps_the_word_and_says_so_without_color(
    verdict: str, wide: bool, ascii_only: bool, expected: str
) -> None:
    assert (
        themes.verdict_cell(verdict, superseded=True, wide=wide, ascii_only=ascii_only) == expected
    )


def test_the_superseded_mark_is_plain_text() -> None:
    for wide in (True, False):
        assert themes.verdict_cell(
            "approved", superseded=True, wide=wide, ascii_only=True
        ).isascii()


def test_an_unknown_verdict_word_renders_as_itself_and_never_raises() -> None:
    for wide in (True, False):
        for ascii_only in (True, False):
            cell = themes.verdict_cell(
                "superseded", superseded=False, wide=wide, ascii_only=ascii_only
            )
            assert "superseded" in cell or not wide
