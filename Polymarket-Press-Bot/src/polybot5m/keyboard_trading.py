"""Interactive keyboard trading — select slug, place/cancel limit orders."""

from __future__ import annotations

import asyncio
import sys
import termios
import tty
from dataclasses import dataclass
from typing import Any

import aiohttp
from rich.console import Console

from polybot5m.config import KeyboardTradingConfig, Settings
from polybot5m.data.gamma import GammaClient
from polybot5m.data.models import resolve_outcome_token_ids
from polybot5m.execution.clob_client import ClobClient

console = Console()


@dataclass
class SelectedSlug:
    slug: str
    condition_id: str
    yes_token: str
    no_token: str


def _clob_order_id_from_response(resp: Any) -> str | None:
    if not isinstance(resp, dict):
        return None
    for key in ("orderID", "orderId", "order_id", "id"):
        raw = resp.get(key)
        if raw is None:
            continue
        s = str(raw).strip()
        if s:
            return s
    return None


def _order_remaining_size(order: dict[str, Any]) -> float:
    try:
        original = float(order.get("original_size") or order.get("size") or 0)
    except (TypeError, ValueError):
        original = 0.0
    try:
        matched = float(order.get("size_matched") or 0)
    except (TypeError, ValueError):
        matched = 0.0
    return max(0.0, original - matched)


def _token_label(token_id: str, selected: SelectedSlug) -> str:
    if token_id == selected.yes_token:
        return "Yes"
    if token_id == selected.no_token:
        return "No"
    return token_id[:8] + "…"


async def _read_key() -> str:
    def _read() -> str:
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setraw(fd)
            ch = sys.stdin.read(1)
            if ch == "\x03":
                raise KeyboardInterrupt
            return ch
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)

    return await asyncio.to_thread(_read)


class KeyboardTradingSession:
    def __init__(
        self,
        settings: Settings,
        clob_client: ClobClient | None,
        *,
        dry_run: bool,
    ) -> None:
        self._settings = settings
        self._kt: KeyboardTradingConfig = settings.keyboard_trading
        self._clob = clob_client
        self._dry_run = dry_run
        self._selected: SelectedSlug | None = None
        self._slug_buffer = ""
        self._gamma: GammaClient | None = None
        self._http: aiohttp.ClientSession | None = None

    async def __aenter__(self) -> KeyboardTradingSession:
        self._http = aiohttp.ClientSession()
        self._gamma = GammaClient(self._settings.api.gamma_url, self._http)
        return self

    async def __aexit__(self, *args: object) -> None:
        if self._http is not None:
            await self._http.close()

    def _print_banner(self) -> None:
        console.print("[bold green]Polymarket Press Bot[/bold green] — keyboard trading")
        console.print(f"  dry_run={self._dry_run}")
        kt = self._kt
        console.print(
            f"  buy={kt.buy_shares:g} @ {kt.buy_price:g} | "
            f"sell={kt.sell_shares:g} @ {kt.sell_price:g} | type={kt.order_type}"
        )
        console.print(
            "  keys: type slug + [Enter] select | 1/2=buy Yes/No | 4/5=sell Yes/No | 0=cancel"
        )
        console.print("")

    def _print_status(self) -> None:
        if self._selected is None:
            console.print("[yellow]No slug selected[/yellow]")
        else:
            console.print(f"[green]{self._selected.slug} selected[/green]")
            console.print("[cyan]plz make the order[/cyan]")

    async def _fetch_slug(self, slug: str) -> SelectedSlug | None:
        assert self._gamma is not None
        try:
            event = await self._gamma.fetch_event_by_slug(slug.strip())
        except Exception as e:
            console.print(f"[red]Failed to load slug {slug!r}: {e}[/red]")
            return None
        if not event.markets:
            console.print(f"[red]No markets found for slug {slug!r}[/red]")
            return None
        market = event.markets[0]
        try:
            yes_token, no_token = resolve_outcome_token_ids(market)
        except ValueError as e:
            console.print(f"[red]Invalid market tokens for {slug!r}: {e}[/red]")
            return None
        condition_id = (market.condition_id or "").strip()
        if not condition_id:
            console.print(f"[red]Missing condition_id for {slug!r}[/red]")
            return None
        return SelectedSlug(
            slug=slug.strip(),
            condition_id=condition_id,
            yes_token=yes_token,
            no_token=no_token,
        )

    async def _select_slug(self, slug: str) -> None:
        selected = await self._fetch_slug(slug)
        if selected is None:
            return
        self._selected = selected
        console.print("")
        self._print_status()
        await self._print_position_and_orders(selected)
        console.print("")

    async def _submit_limit_order(
        self,
        *,
        side: str,
        token_id: str,
        price: float,
        shares: float,
    ) -> tuple[bool, str | None]:
        if not (price > 0 and shares > 0):
            return False, None
        if self._dry_run:
            return True, "dry_run"
        if self._clob is None:
            console.print("[red]CLOB client not initialized (set PRIVATE_KEY)[/red]")
            return False, None
        try:
            neg_risk = bool(await self._clob.get_neg_risk(token_id))
            tick_size = await self._clob.get_tick_size(token_id)
            signed = self._clob.create_order(
                token_id,
                side,
                price,
                shares,
                neg_risk=neg_risk,
                tick_size=tick_size,
            )
            resp = await self._clob.post_order(signed, order_type=self._kt.order_type)
            return True, _clob_order_id_from_response(resp)
        except Exception as e:
            console.print(f"[red]Order error: {e}[/red]")
            return False, None

    async def _fetch_open_orders(self, selected: SelectedSlug) -> list[dict[str, Any]]:
        if self._clob is None or self._dry_run:
            return []
        orders = await self._clob.get_open_orders(market=selected.condition_id)
        out: list[dict[str, Any]] = []
        for o in orders:
            status = str(o.get("status") or "").lower()
            if status and status not in ("live", "open", "active"):
                continue
            remaining = _order_remaining_size(o)
            if remaining <= 0:
                continue
            out.append(o)
        return out

    async def _print_position_and_orders(self, selected: SelectedSlug) -> None:
        console.print("[bold]--- Position ---[/bold]")
        if self._clob is None or self._dry_run:
            console.print("  Yes: (unavailable in dry_run)")
            console.print("  No:  (unavailable in dry_run)")
        else:
            try:
                yes_sh, no_sh = await self._clob.get_outcome_shares(
                    selected.yes_token,
                    selected.no_token,
                    sync=True,
                )
                console.print(f"  Yes: {yes_sh:.4f} shares")
                console.print(f"  No:  {no_sh:.4f} shares")
            except Exception as e:
                console.print(f"  [red]Balance fetch failed: {e}[/red]")

        console.print("[bold]--- Unfilled limit orders ---[/bold]")
        orders = await self._fetch_open_orders(selected)
        if not orders:
            console.print("  (none)")
            return
        for o in orders:
            side = str(o.get("side") or "?").upper()
            price = o.get("price") or "?"
            asset = str(o.get("asset_id") or "")
            label = _token_label(asset, selected)
            remaining = _order_remaining_size(o)
            oid = str(o.get("id") or o.get("orderID") or "")[:16]
            console.print(f"  {side} {label} {remaining:g} @ {price}  id={oid}…")

    async def _place_order(self, key: str) -> None:
        selected = self._selected
        if selected is None:
            console.print("[yellow]No slug selected — type slug and press Enter[/yellow]")
            return

        kt = self._kt
        if key == "1":
            msg = f"Buy {kt.buy_shares:g} shares Yes token with {kt.buy_price:g} price"
            side, token_id, price, shares = "BUY", selected.yes_token, kt.buy_price, kt.buy_shares
        elif key == "2":
            msg = f"Buy {kt.buy_shares:g} shares No token with {kt.buy_price:g} price"
            side, token_id, price, shares = "BUY", selected.no_token, kt.buy_price, kt.buy_shares
        elif key == "4":
            msg = f"Sell {kt.sell_shares:g} shares Yes token with {kt.sell_price:g} price"
            side, token_id, price, shares = "SELL", selected.yes_token, kt.sell_price, kt.sell_shares
        elif key == "5":
            msg = f"Sell {kt.sell_shares:g} shares No token with {kt.sell_price:g} price"
            side, token_id, price, shares = "SELL", selected.no_token, kt.sell_price, kt.sell_shares
        else:
            return

        console.print("")
        console.print(f"[bold]{msg}[/bold]")
        ok, oid = await self._submit_limit_order(
            side=side,
            token_id=token_id,
            price=price,
            shares=shares,
        )
        if ok:
            oid_txt = f" order_id={oid}" if oid else ""
            console.print(f"[green]Order submitted OK{oid_txt}[/green]")
        else:
            console.print("[red]Order failed[/red]")
        await self._print_position_and_orders(selected)
        console.print("")

    async def _cancel_orders(self) -> None:
        selected = self._selected
        if selected is None:
            console.print("[yellow]No slug selected — type slug and press Enter[/yellow]")
            return
        console.print("")
        if self._dry_run:
            console.print("[yellow]dry_run: would cancel all unfilled orders[/yellow]")
        elif self._clob is None:
            console.print("[red]CLOB client not initialized[/red]")
        else:
            try:
                await self._clob.cancel_market_orders(market=selected.condition_id)
                console.print(
                    f"[green]Cancelled all unfilled orders for {selected.slug}[/green]"
                )
            except Exception as e:
                console.print(f"[red]Cancel failed: {e}[/red]")
        await self._print_position_and_orders(selected)
        console.print("")

    async def _handle_hotkey(self, key: str) -> None:
        if key == "0":
            await self._cancel_orders()
        elif key in ("1", "2", "4", "5"):
            await self._place_order(key)

    async def run(self) -> None:
        self._print_banner()
        self._print_status()
        console.print("")
        sys.stdout.write("> ")
        sys.stdout.flush()

        while True:
            try:
                ch = await _read_key()
            except KeyboardInterrupt:
                console.print("\n[yellow]Interrupted — exiting[/yellow]")
                break

            if ch in ("\r", "\n"):
                sys.stdout.write("\n")
                sys.stdout.flush()
                slug = self._slug_buffer.strip()
                self._slug_buffer = ""
                if slug:
                    await self._select_slug(slug)
                sys.stdout.write("> ")
                sys.stdout.flush()
                continue

            if ch in ("\x7f", "\b"):
                if self._slug_buffer:
                    self._slug_buffer = self._slug_buffer[:-1]
                    sys.stdout.write("\b \b")
                    sys.stdout.flush()
                continue

            if ch in ("0", "1", "2", "4", "5") and not self._slug_buffer:
                sys.stdout.write("\n")
                sys.stdout.flush()
                await self._handle_hotkey(ch)
                sys.stdout.write("> ")
                sys.stdout.flush()
                continue

            if ch.isprintable():
                self._slug_buffer += ch
                sys.stdout.write(ch)
                sys.stdout.flush()


async def run_keyboard_trading(settings: Settings, clob_client: ClobClient | None) -> None:
    async with KeyboardTradingSession(
        settings,
        clob_client,
        dry_run=bool(settings.bot.dry_run),
    ) as session:
        await session.run()
