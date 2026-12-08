"""Buy2 late rising-ask entry gate."""

from __future__ import annotations

from polybot5m.buy2_logic import Buy2Config, Buy2Tracker


def _tracker(**kwargs: object) -> Buy2Tracker:
    cfg = Buy2Config(
        enabled=True,
        **{k: v for k, v in kwargs.items() if k in Buy2Config.__dataclass_fields__},
    )
    return Buy2Tracker(cfg)


def _feed(t: Buy2Tracker, asks: list[tuple[float, float]], *, t_minus_s: float) -> str | None:
    last = None
    for ay, an in asks:
        last = t.evaluate(t_minus_s=t_minus_s, best_ask_yes=ay, best_ask_no=an)
    return last


def test_four_samples_strictly_rising_fires_yes() -> None:
    t = _tracker()
    assert (
        _feed(t, [(0.50, 0.20), (0.55, 0.20), (0.58, 0.20), (0.62, 0.20)], t_minus_s=4.0)
        == "YES"
    )


def test_three_samples_not_enough() -> None:
    t = _tracker()
    assert _feed(t, [(0.50, 0.20), (0.55, 0.20), (0.62, 0.20)], t_minus_s=4.0) is None


def test_flat_tick_blocks() -> None:
    t = _tracker()
    assert (
        _feed(t, [(0.50, 0.20), (0.55, 0.20), (0.55, 0.20), (0.70, 0.20)], t_minus_s=4.0)
        is None
    )


def test_min_best_ask_inclusive() -> None:
    t = _tracker(min_best_ask=0.6)
    assert (
        _feed(t, [(0.50, 0.20), (0.55, 0.20), (0.58, 0.20), (0.60, 0.20)], t_minus_s=4.0)
        == "YES"
    )
    t2 = _tracker(min_best_ask=0.6)
    assert (
        _feed(t2, [(0.50, 0.20), (0.55, 0.20), (0.58, 0.20), (0.599, 0.20)], t_minus_s=4.0)
        is None
    )


def test_outside_window_records_but_does_not_fire() -> None:
    t = _tracker()
    assert (
        _feed(t, [(0.50, 0.20), (0.55, 0.20), (0.58, 0.20), (0.70, 0.20)], t_minus_s=6.0)
        is None
    )
    assert t.evaluate(t_minus_s=4.0, best_ask_yes=0.75, best_ask_no=0.20) == "YES"


def test_zero_ask_resets_history() -> None:
    t = _tracker()
    _feed(t, [(0.50, 0.20), (0.55, 0.20), (0.58, 0.20)], t_minus_s=4.0)
    assert t.evaluate(t_minus_s=4.0, best_ask_yes=0.0, best_ask_no=0.20) is None
    assert t.evaluate(t_minus_s=4.0, best_ask_yes=0.70, best_ask_no=0.20) is None


def test_both_qualify_picks_higher_last_ask() -> None:
    t = _tracker()
    yes = [(0.50, 0.51), (0.55, 0.56), (0.58, 0.59), (0.62, 0.70)]
    assert _feed(t, yes, t_minus_s=3.0) == "NO"


def test_window_bounds() -> None:
    t = _tracker()
    seq = [(0.50, 0.20), (0.55, 0.20), (0.58, 0.20), (0.70, 0.20)]
    assert _feed(t, seq, t_minus_s=5.0) == "YES"
    t2 = _tracker()
    assert _feed(t2, seq, t_minus_s=0.0) is None


def test_max_buy2s_per_slug_and_freeze() -> None:
    t = _tracker(max_buy2s_per_slug=1)
    assert (
        _feed(t, [(0.50, 0.20), (0.55, 0.20), (0.58, 0.20), (0.70, 0.20)], t_minus_s=4.0)
        == "YES"
    )
    t.on_buy_submitted("YES")
    assert t.evaluate(t_minus_s=4.0, best_ask_yes=0.80, best_ask_no=0.20) is None
    t.freeze_slug()
    assert t.active is False
