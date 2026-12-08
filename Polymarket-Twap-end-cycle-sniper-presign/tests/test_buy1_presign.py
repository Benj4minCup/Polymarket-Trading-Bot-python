"""Buy1 presign store: sided buys and hedge consumption."""

from __future__ import annotations

from polybot5m.buy1_presign import Buy1PresignStore, opposite_outcome


def _store(**kwargs: object) -> Buy1PresignStore:
    defaults = dict(
        yes_token_id="yes_tok",
        no_token_id="no_tok",
        buy_limit_price=0.99,
        sell_limit_price=0.01,
        size_shares=20.0,
    )
    defaults.update(kwargs)
    s = Buy1PresignStore(**defaults)  # type: ignore[arg-type]
    s.signed_buy_yes = object()
    s.signed_buy_no = object()
    return s


def test_opposite_outcome() -> None:
    assert opposite_outcome("YES") == "NO"
    assert opposite_outcome("NO") == "YES"


def test_buy1_takes_one_side_keeps_other_for_hedge() -> None:
    s = _store()
    yes_obj = s.signed_buy_yes
    signed = s.take_buy1_presigned("YES")
    assert signed is yes_obj
    assert s.signed_buy_yes is None
    assert s.signed_buy_no is not None
    assert s.buy1_outcome == "YES"


def test_hedge_consumes_opposite_presign_once() -> None:
    s = _store()
    s.take_buy1_presigned("YES")
    no_obj = s.signed_buy_no
    h1 = s.take_hedge_presigned("NO")
    h2 = s.take_hedge_presigned("NO")
    assert h1 is no_obj
    assert h2 is None
    assert s.hedge_buy_consumed


def test_risk2_presign_requires_matching_size() -> None:
    s = _store()
    sell_obj = object()
    s.signed_sell = sell_obj
    s.signed_sell_shares = 10.0
    assert s.take_risk2_presigned(10.0) is sell_obj
    s.signed_sell = sell_obj
    s.signed_sell_shares = 10.0
    assert s.take_risk2_presigned(9.99) is None
