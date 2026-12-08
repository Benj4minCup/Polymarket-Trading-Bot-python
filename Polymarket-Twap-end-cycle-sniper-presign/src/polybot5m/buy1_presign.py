"""Pre-sign Buy1 / Risk1 / Risk3 buys and Risk2 sells for fast post-only submission."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Outcome = Literal["YES", "NO"]


def _norm_outcome(outcome: str | None) -> Outcome | None:
    o = str(outcome or "").upper().strip()
    if o == "YES":
        return "YES"
    if o == "NO":
        return "NO"
    return None


def opposite_outcome(outcome: str) -> Outcome | None:
    o = _norm_outcome(outcome)
    if o == "YES":
        return "NO"
    if o == "NO":
        return "YES"
    return None


async def _sign_limit(
    clob_client: Any,
    *,
    token_id: str,
    side: str,
    price: float,
    shares: float,
) -> Any:
    neg_risk = bool(await clob_client.get_neg_risk(token_id))
    tick_size = await clob_client.get_tick_size(token_id)
    return clob_client.create_order(
        token_id,
        side,
        price,
        shares,
        neg_risk=neg_risk,
        tick_size=tick_size,
    )


@dataclass
class Buy1PresignStore:
    """
    At slug start: presign YES and NO GTC buys at buy limit price.
    On Buy1: post presigned buy for chosen side; opposite presigned buy waits for Risk1/Risk3.
    After Buy1: presign sell on bought side at risk2 limit price (refreshed on fill size).
    """

    yes_token_id: str
    no_token_id: str
    buy_limit_price: float
    sell_limit_price: float
    size_shares: float
    signed_buy_yes: Any | None = field(default=None, repr=False)
    signed_buy_no: Any | None = field(default=None, repr=False)
    signed_sell: Any | None = field(default=None, repr=False)
    signed_sell_shares: float | None = None
    buy1_outcome: Outcome | None = None
    hedge_buy_consumed: bool = False

    async def prepare_slug_buy_presigns(self, clob_client: Any) -> None:
        """Sign both-sided Buy1/Risk hedge buys (not posted)."""
        sz = float(self.size_shares)
        px = float(self.buy_limit_price)
        if not (sz > 0 and px > 0):
            return
        self.signed_buy_yes = await _sign_limit(
            clob_client,
            token_id=self.yes_token_id,
            side="BUY",
            price=px,
            shares=sz,
        )
        self.signed_buy_no = await _sign_limit(
            clob_client,
            token_id=self.no_token_id,
            side="BUY",
            price=px,
            shares=sz,
        )

    def _pop_buy_presign(self, outcome: Outcome) -> Any | None:
        if outcome == "YES":
            signed, self.signed_buy_yes = self.signed_buy_yes, None
            return signed
        signed, self.signed_buy_no = self.signed_buy_no, None
        return signed

    def take_buy1_presigned(self, outcome: str) -> Any | None:
        """Consume presigned buy for Buy1 side; opposite side kept for hedge."""
        o = _norm_outcome(outcome)
        if o is None:
            return None
        self.buy1_outcome = o
        return self._pop_buy_presign(o)

    def take_hedge_presigned(self, hedge_outcome: str) -> Any | None:
        """Consume presigned opposite-side buy for Risk1/Risk3 (once per slug)."""
        if self.hedge_buy_consumed:
            return None
        o = _norm_outcome(hedge_outcome)
        if o is None:
            return None
        signed = self._pop_buy_presign(o)
        if signed is not None:
            self.hedge_buy_consumed = True
        return signed

    async def on_buy1_submitted(self, clob_client: Any, outcome: str) -> None:
        """Presign Risk2 sell on bought side at submit size (refreshed when fill known)."""
        o = _norm_outcome(outcome) or self.buy1_outcome
        if o is None:
            return
        self.buy1_outcome = o
        await self.refresh_sell_presigned(
            clob_client,
            outcome=o,
            shares=float(self.size_shares),
        )

    async def refresh_sell_presigned(
        self,
        clob_client: Any,
        *,
        outcome: str,
        shares: float,
    ) -> None:
        o = _norm_outcome(outcome) or self.buy1_outcome
        if o is None:
            return
        sz = float(shares)
        px = float(self.sell_limit_price)
        if not (sz > 0 and px > 0):
            return
        if (
            self.signed_sell is not None
            and self.signed_sell_shares is not None
            and abs(self.signed_sell_shares - sz) <= 1e-9
        ):
            return
        token_id = self.yes_token_id if o == "YES" else self.no_token_id
        self.signed_sell = await _sign_limit(
            clob_client,
            token_id=token_id,
            side="SELL",
            price=px,
            shares=sz,
        )
        self.signed_sell_shares = sz

    def take_risk2_presigned(self, shares: float) -> Any | None:
        """Return presigned sell if size matches; caller must re-sign on mismatch."""
        sz = float(shares)
        if self.signed_sell is None or self.signed_sell_shares is None:
            return None
        if abs(self.signed_sell_shares - sz) > 1e-6:
            return None
        signed, self.signed_sell = self.signed_sell, None
        self.signed_sell_shares = None
        return signed


__all__ = [
    "Buy1PresignStore",
    "opposite_outcome",
]
