"""Pure scoring / decision / component math (no DB)."""

import uuid
from datetime import date, datetime, timezone
from decimal import Decimal as D

from app.ai.transaction_matcher import MatchCandidate, build_components, decide, score_match

DAY = date(2025, 12, 10)


def at(day: int, hour: int = 0) -> datetime:
    return datetime(2025, 12, day, hour, tzinfo=timezone.utc)


def cand(amount, when, splits=False):
    return MatchCandidate(uuid.uuid4(), D(amount), when, splits)


def test_score_bands():
    assert score_match(D("100"), DAY, D("100.00"), at(10, 15)) == D("0.99")
    assert score_match(D("100"), DAY, D("100"), at(9)) == D("0.95")
    assert score_match(D("100"), DAY, D("100"), at(11)) == D("0.95")
    assert score_match(D("100"), DAY, D("100"), at(8)) == D("0.85")  # exact but 2 days
    assert score_match(D("100"), DAY, D("102"), at(10)) == D("0.85")  # near amount, same day
    assert score_match(D("100"), DAY, D("100.004"), at(10)) == D("0.99")  # equal after 2dp


def test_window_boundaries_inclusive():
    assert score_match(D("100"), DAY, D("95.00"), at(10)) == D("0.85")
    assert score_match(D("100"), DAY, D("105.00"), at(10)) == D("0.85")
    assert score_match(D("100"), DAY, D("94.99"), at(10)) is None
    assert score_match(D("100"), DAY, D("105.01"), at(10)) is None
    assert score_match(D("100"), DAY, D("100"), at(7)) == D("0.85")  # exactly 3 days
    assert score_match(D("100"), DAY, D("100"), at(13)) == D("0.85")
    assert score_match(D("100"), DAY, D("100"), at(6)) is None
    assert score_match(D("100"), DAY, D("100"), at(14)) is None


def test_decide_actions():
    exact = cand("100", at(10))
    assert decide(D("100"), DAY, [exact]).action == "auto_merge"
    one_day = decide(D("100"), DAY, [cand("100", at(11))])
    assert one_day.action == "potential" and one_day.score == D("0.95")
    assert decide(D("100"), DAY, [cand("103", at(10))]).action == "none"  # 0.85 < 0.90
    assert decide(D("100"), DAY, [cand("500", at(10))]).action == "none"
    assert decide(D("100"), DAY, []).action == "none"


def test_best_score_wins_and_ties_never_auto_merge():
    a, b = cand("100", at(10)), cand("100", at(11))
    d = decide(D("100"), DAY, [b, a])
    assert d.action == "auto_merge" and d.candidate is a
    t1, t2 = cand("100", at(10)), cand("100", at(10))
    tie = decide(D("100"), DAY, [t1, t2])
    assert tie.action == "potential" and set(tie.tied_ids) == {t1.transaction_id, t2.transaction_id}
    low_tie = decide(D("100"), DAY, [cand("102", at(10)), cand("98", at(10))])
    assert low_tie.action == "none"


def test_split_bearing_best_never_auto_merges():
    d = decide(D("100"), DAY, [cand("100", at(10), splits=True)])
    assert d.action == "potential" and d.candidate.has_splits and d.score == D("0.99")


def total(components):
    return sum((a for _, a, _ in components), D("0"))


def test_build_components_adds_balancing_when_under():
    c1, c2, fb = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    out = build_components([(c1, D("100"), "a"), (c2, D("120"), "b")], D("250.00"), fb)
    assert total(out) == D("250.00")
    assert out[-1] == (fb, D("30.00"), "Tax/fees/rounding")


def test_build_components_exact_has_no_extra():
    c1, fb = uuid.uuid4(), uuid.uuid4()
    out = build_components([(c1, D("250"), "a")], D("250"), fb)
    assert out == [(c1, D("250.00"), "a")]


def test_build_components_scales_down_when_over():
    cs = [uuid.uuid4() for _ in range(3)]
    out = build_components([(cs[0], D("100"), "a"), (cs[1], D("100"), "b"), (cs[2], D("100.01"), "c")], D("250"), uuid.uuid4())
    assert total(out) == D("250.00") and len(out) == 3 and all(a > 0 for _, a, _ in out)
    assert [c for c, _, _ in out] == cs


def test_build_components_tiny_items_never_break_the_sum():
    fb = uuid.uuid4()
    items = [(uuid.uuid4(), D("0.01"), str(i)) for i in range(50)] + [(uuid.uuid4(), D("100"), "big")]
    out = build_components(items, D("10.00"), fb)
    assert total(out) == D("10.00") and all(a > 0 for _, a, _ in out)


def test_build_components_no_items():
    fb = uuid.uuid4()
    assert build_components([], D("42.5"), fb) == [(fb, D("42.50"), "Tax/fees/rounding")]
