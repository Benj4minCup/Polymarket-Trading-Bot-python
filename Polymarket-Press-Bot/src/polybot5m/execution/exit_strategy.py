"""BTC monitor context for strike/spot metrics in wave output."""

from __future__ import annotations

from typing import Any

from polybot5m.trading_process_log import BtcStrategySnapshot


class BtcMonitorCoordinator:
    """Tracks BTC spot-minus-strike metrics and top-of-book for monitor wave output."""

    def __init__(self) -> None:
        self._btc_snapshot = BtcStrategySnapshot()
        self._prev_slug_last_tick: dict[str, Any] | None = None
        self._early_prediction_logged = False

    def update_btc_strategy_context(
        self,
        *,
        spot_minus_strike_btc: float | None = None,
        averge_spot_minus_btc: float | None = None,
        difference_rate_btc: float | None = None,
        best_bid_yes: float = 0.0,
        best_bid_no: float = 0.0,
        best_ask_yes: float = 0.0,
        best_ask_no: float = 0.0,
    ) -> None:
        snap = self._btc_snapshot
        if spot_minus_strike_btc is not None:
            snap.spot_minus_strike_btc = float(spot_minus_strike_btc)
            snap.record_spot_minus_strike_btc(snap.spot_minus_strike_btc)
        if averge_spot_minus_btc is not None:
            snap.averge_spot_minus_btc = float(averge_spot_minus_btc)
        if difference_rate_btc is not None:
            snap.difference_rate_btc = float(difference_rate_btc)
        if best_bid_yes > 0:
            snap.yes_best_bid = float(best_bid_yes)
        if best_bid_no > 0:
            snap.no_best_bid = float(best_bid_no)
        if best_ask_yes > 0:
            snap.yes_best_ask = float(best_ask_yes)
        if best_ask_no > 0:
            snap.no_best_ask = float(best_ask_no)

    def reset_btc_epoch_stats(self) -> None:
        self._btc_snapshot.reset_epoch()
        self._early_prediction_logged = False

    @property
    def prev_slug_last_tick(self) -> dict[str, Any] | None:
        return self._prev_slug_last_tick

    def set_prev_slug_last_tick(self, tick: dict[str, Any] | None) -> None:
        self._prev_slug_last_tick = dict(tick) if tick else None

    @property
    def early_prediction_logged(self) -> bool:
        return self._early_prediction_logged

    def mark_early_prediction_logged(self) -> None:
        self._early_prediction_logged = True

    def btc_wave_extrema(self) -> tuple[float | None, float | None]:
        snap = self._btc_snapshot
        return snap.max_spot_minus_strike_btc, snap.min_spot_minus_strike_btc
