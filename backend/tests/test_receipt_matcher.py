"""Pure matching decision / component math (no DB). Phase 18.2 time gate and payment-line conflicts; 22.19 amount band, no veto."""

import uuid
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D

from app.ai.transaction_matcher import MatchCandidate, ReceiptFacts, build_components, decide, judge

IST = timezone(timedelta(hours=5, minutes=30))
DAY = date(2025, 12, 10)


def ist(hour, minute=0, day=10):
    return datetime(2025, 12, day, hour, minute, tzinfo=IST)


def facts(total="100", printed=None, day=DAY, **kw):
    return ReceiptFacts(D(total), day, printed, **kw)


def cand(amount="100", when=None, precision="minute", splits=False, **kw):
    return MatchCandidate(uuid.uuid4(), D(amount), when or ist(20, 52), splits, precision, **kw)


def test_amount_must_be_inside_the_band_to_match():
    # 22.19: a close amount is a possible match (band max(Rs 10, 5%)); only a far one is none
    assert decide(facts("100"), [cand("103")]).action == "potential"
    assert decide(facts("100"), [cand("99.99")]).action == "potential"
    assert decide(facts("100"), [cand("150")]).action == "none"
    assert decide(facts("100"), [cand("100.004")]).action == "potential"  # equal after 2 dp (no printed time: only possible)
    assert decide(facts("100", ist(20, 30)), [cand("100.00")]).action == "auto_merge"
    assert decide(facts("100"), []).action == "none"


def test_bill_printed_40_minutes_before_the_payment_is_auto():
    d = decide(facts(printed=ist(20, 12)), [cand(when=ist(20, 52))])
    assert d.action == "auto_merge" and d.code == "time_window"


def test_12_hour_print_0847_pm_against_bank_2052_is_auto():
    printed = datetime(2025, 12, 10, 20, 47, tzinfo=IST)  # "08:47 PM" read as 24-hour 20:47
    assert decide(facts(printed=printed), [cand(when=ist(20, 52))]).action == "auto_merge"


def test_12_hour_misread_0847_am_against_2052_is_possible_only():
    printed = datetime(2025, 12, 10, 8, 47, tzinfo=IST)
    assert decide(facts(printed=printed), [cand(when=ist(20, 52))]).action == "potential"  # 22.19: no veto


def test_time_gate_edges():
    bank = ist(20, 52)
    ok = lambda printed: decide(facts(printed=printed), [cand(when=bank)])  # noqa: E731
    assert ok(bank - timedelta(minutes=60)).action == "auto_merge"
    assert ok(bank + timedelta(minutes=5)).action == "auto_merge"
    assert ok(bank - timedelta(minutes=61)).action == "potential"
    assert ok(bank + timedelta(minutes=6)).action == "potential"
    assert ok(bank - timedelta(hours=3)).action == "potential"
    assert ok(bank - timedelta(hours=3, minutes=1)).action == "potential"  # 22.19: the 3 h veto is gone
    assert ok(bank + timedelta(hours=4)).action == "potential"
    assert ok(bank + timedelta(hours=4, minutes=1)).action == "potential"  # and the 4 h one


def test_no_printed_time_is_potential_never_auto():
    d = decide(facts(), [cand()])
    assert d.action == "potential" and d.code == "no_printed_time"


def test_bank_transaction_without_a_time_is_potential():
    d = decide(facts(printed=ist(20, 50)), [cand(precision="day", when=ist(12))])
    assert d.action == "potential" and d.code == "no_bank_time"
    far = decide(facts(printed=ist(2, 0)), [cand(precision="day", when=ist(12))])
    assert far.action == "potential"


def test_one_day_apart_is_potential_even_with_a_close_time():
    d = decide(facts(printed=ist(23, 58)), [cand(when=ist(0, 3, day=11))])
    assert d.action == "potential" and d.code == "other_day"
    assert decide(facts(), [cand(when=ist(12, day=12))]).action == "potential"  # 22.19: two days is still possible
    assert decide(facts(), [cand(when=ist(12, day=13))]).action == "none"  # three days: no match


def test_receipt_reference_equal_to_the_bank_reference_is_auto_even_two_hours_apart():
    rrn = "123456789012"
    d = decide(facts(printed=ist(18, 50), rrn=rrn), [cand(when=ist(20, 52), rrns=frozenset({rrn}))])
    assert d.action == "auto_merge" and d.code == "same_reference"
    other = decide(facts(printed=ist(20, 50), rrn=rrn), [cand(rrns=frozenset({"999999999999"}))])
    assert other.action == "auto_merge" and other.code == "time_window"  # a different reference is not evidence against it
    nokey = decide(facts(printed=ist(18, 50), rrn=rrn), [cand(when=ist(20, 52))])
    assert nokey.action == "potential"


def test_reference_names_the_payment_even_among_twins():
    rrn = "123456789012"
    keyed, twin = cand(when=ist(20, 52), rrns=frozenset({rrn})), cand(when=ist(20, 50))
    d = decide(facts(printed=ist(20, 51), rrn=rrn), [twin, keyed])
    assert d.action == "auto_merge" and d.candidate is keyed


def test_reference_does_not_beat_a_split_or_the_amount():
    rrn = "123456789012"
    assert decide(facts(rrn=rrn), [cand(splits=True, rrns=frozenset({rrn}))]).action == "potential"
    assert decide(facts("100", rrn=rrn), [cand("150", rrns=frozenset({rrn}))]).action == "none"  # outside the band


def test_cash_receipt_is_never_auto():
    d = decide(facts(printed=ist(20, 50), method="cash"), [cand()])
    assert d.action == "potential" and d.code == "cash"


def test_card_last_four_mismatch_is_never_auto():
    d = decide(facts(printed=ist(20, 50), last_four="1111"), [cand(last_fours=("2222",))])
    assert d.action == "potential" and d.code == "other_card"
    assert decide(facts(printed=ist(20, 50), last_four="1111"), [cand(last_fours=("1111",))]).action == "auto_merge"
    assert decide(facts(printed=ist(20, 50), last_four="1111"), [cand()]).action == "auto_merge"


def test_a_cash_receipt_far_in_time_is_possible_only():
    assert decide(facts(printed=ist(8, 0), method="cash"), [cand(when=ist(20, 52))]).action == "potential"


def test_two_coffees_five_minutes_apart_are_never_cross_merged():
    first, second = cand("180", ist(9, 1)), cand("180", ist(9, 6))
    d = decide(facts("180", ist(9, 0)), [first, second])
    assert d.action == "potential" and d.code == "tie"
    assert set(d.tied_ids) == {first.transaction_id, second.transaction_id}
    # An hour apart the earlier payment is the only one inside the window of a print at 09:00.
    late = cand("180", ist(11, 0))
    only = decide(facts("180", ist(9, 0)), [first, late])
    assert only.action == "potential" and only.code == "tie"  # a second one still fits: never guess
    five_hours = decide(facts("180", ist(9, 0)), [first, cand("180", ist(14, 0))])
    assert five_hours.action == "potential" and five_hours.code == "tie" and five_hours.candidate is first  # 22.19: no veto, nearer first


def test_split_bearing_target_never_auto_merges():
    d = decide(facts(printed=ist(20, 50)), [cand(splits=True)])
    assert d.action == "potential" and d.candidate.has_splits and d.code == "has_splits"


def test_judge_is_none_for_a_far_amount():
    assert judge(facts("100"), cand("150")) is None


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
